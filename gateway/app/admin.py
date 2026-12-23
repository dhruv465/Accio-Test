"""Management API: teams, keys, prompts and evals. Needs the ADMIN_TOKEN as a bearer token."""

import json
import secrets
from datetime import UTC, datetime

import asyncpg
from fastapi import APIRouter, Depends, Request

from .errors import GatewayError, bad_request, invalid_key
from .prompts import check_messages, render
from .routing import POLICIES

MAX_ITEMS = 200
PLAYGROUND = "playground"
PLAYGROUND_MAX_INR = 100
PLAYGROUND_WRITES = 500  # per day


def has_token(request: Request, token: str) -> bool:
    given = request.headers.get("authorization", "")
    return bool(token) and secrets.compare_digest(given.encode(), f"Bearer {token}".encode())


def is_admin(request: Request) -> bool:
    """False for the viewer token. Any other token is refused."""
    settings = request.app.state.settings
    if not settings.admin_token:
        raise not_found("The admin API is switched off.")
    if has_token(request, settings.admin_token):
        return True
    if not has_token(request, settings.viewer_token):
        raise invalid_key()
    return False


async def require_reader(request: Request) -> None:
    """The admin token can do everything. The viewer token can look, and can change one team."""
    if is_admin(request) or request.method == "GET":
        return
    state = request.app.state
    playground = await playground_id(state.teams.pool)
    if playground is None or request.path_params.get("team_id") != str(playground):
        raise GatewayError(
            403, "This login can only change the playground team.", "permission_error", "read_only"
        )
    # The viewer token is public, so there is a limit on how much anyone can write with it.
    key = f"playground:{datetime.now(UTC):%Y-%m-%d}"
    writes = await state.redis.incr(key)
    await state.redis.expire(key, 86400)
    if writes > PLAYGROUND_WRITES:
        raise GatewayError(429, "Too many changes today.", "rate_limit_error", "read_only")


async def playground_id(pool: asyncpg.Pool) -> int | None:
    return await pool.fetchval("SELECT id FROM teams WHERE name = $1", PLAYGROUND)


def not_found(message: str) -> GatewayError:
    return GatewayError(404, message, "invalid_request_error", "not_found")


async def read_json(request: Request) -> dict:
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        raise bad_request("The body must be valid JSON.") from None
    if not isinstance(body, dict):
        raise bad_request("The body must be a JSON object.")
    return body


def text(body: dict, field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise bad_request(f"'{field}' must be a text of 1 to 200 characters.")
    return value.strip()


def number(body: dict, field: str, kinds: tuple = (int,)) -> float | None:
    value = body.get(field)
    if value is not None and (type(value) not in kinds or not 0 <= value <= 1e9):
        raise bad_request(f"'{field}' must be a number from 0 to 1000000000.")
    return value


router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_reader)])


@router.get("/me")
async def me(request: Request) -> dict:
    settings = request.app.state.settings
    return {
        "can_edit": has_token(request, settings.admin_token),
        "playground": await playground_id(request.app.state.teams.pool),
        "models": [m.name for m in settings.models],
    }


@router.get("/teams")
async def list_teams(request: Request) -> dict:
    rows = await request.app.state.teams.pool.fetch(
        """SELECT id, name, routing_policy, rpm, budget_inr::float8, token_budget, blocked_topics,
                  cache_threshold, cache_ttl_seconds, hide_people
           FROM teams WHERE NOT is_eval ORDER BY name"""
    )
    return {"teams": [dict(row) for row in rows]}


def read_settings(body: dict) -> dict:
    """The team settings that are in the body, checked."""
    given = {}
    if "routing_policy" in body:
        if body["routing_policy"] not in POLICIES:
            raise bad_request(f"'routing_policy' must be one of: {', '.join(POLICIES)}.")
        given["routing_policy"] = body["routing_policy"]
    if "rpm" in body:
        given["rpm"] = number(body, "rpm")
        if given["rpm"] == 0:
            raise bad_request("'rpm' must be at least 1.")
    if "budget_inr" in body:
        given["budget_inr"] = number(body, "budget_inr", (int, float))
    if "token_budget" in body:
        given["token_budget"] = number(body, "token_budget")
    if "blocked_topics" in body:
        topics = body["blocked_topics"] or []
        if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
            raise bad_request("'blocked_topics' must be a list of strings.")
        given["blocked_topics"] = topics
    if "hide_people" in body:
        if not isinstance(body["hide_people"], bool):
            raise bad_request("'hide_people' must be true or false.")
        given["hide_people"] = body["hide_people"]
    return given


@router.post("/teams")
async def create_team(request: Request) -> dict:
    body = await read_json(request)
    name = text(body, "name")
    try:
        team_id, api_key = await request.app.state.teams.create(name=name, **read_settings(body))
    except asyncpg.UniqueViolationError:
        raise bad_request("A team with this name already exists.") from None
    return {"id": team_id, "api_key": api_key}


@router.post("/teams/{team_id}")
async def change_team(request: Request, team_id: int) -> dict:
    """Changes only the settings in the body. They apply from the next request."""
    given = read_settings(await read_json(request))
    if not given:
        raise bad_request("There is nothing to change.")
    if not is_admin(request) and "budget_inr" in given:
        budget = given["budget_inr"]
        if budget is None or budget > PLAYGROUND_MAX_INR:
            raise bad_request(f"The playground's budget can be at most ₹{PLAYGROUND_MAX_INR}.")
    await request.app.state.teams.change(team_id, given)
    return {"id": team_id}


@router.get("/teams/{team_id}/keys")
async def list_keys(request: Request, team_id: int) -> dict:
    rows = await request.app.state.teams.pool.fetch(
        """SELECT id, key_prefix, created_at, revoked_at FROM api_keys
           WHERE team_id = $1 ORDER BY id DESC LIMIT 50""",
        team_id,
    )
    return {"keys": [dict(row) for row in rows]}


@router.post("/teams/{team_id}/keys")
async def add_key(request: Request, team_id: int) -> dict:
    teams = request.app.state.teams
    await teams.get(team_id)
    return {"api_key": await teams.add_key(team_id)}


@router.post("/teams/{team_id}/keys/{key_id}/revoke")
async def revoke_key(request: Request, team_id: int, key_id: int) -> dict:
    if not await request.app.state.teams.revoke_key(team_id, key_id):
        raise not_found("This team has no working key with this id.")
    return {"id": key_id}


@router.get("/teams/{team_id}/prompts")
async def list_prompts(request: Request, team_id: int) -> dict:
    rows = await request.app.state.teams.pool.fetch(
        """SELECT p.name, p.live_version, v.version, v.messages, v.note, v.created_at
           FROM prompts p JOIN prompt_versions v ON v.prompt_id = p.id
           WHERE p.team_id = $1 ORDER BY p.name, v.version""",
        team_id,
    )
    prompts: dict[str, dict] = {}
    for row in rows:
        prompt = prompts.setdefault(
            row["name"], {"name": row["name"], "live_version": row["live_version"], "versions": []}
        )
        prompt["versions"].append(
            {
                "version": row["version"],
                "messages": json.loads(row["messages"]),
                "note": row["note"],
                "created_at": row["created_at"],
            }
        )
    return {"prompts": list(prompts.values())}


@router.post("/teams/{team_id}/prompts")
async def add_prompt_version(request: Request, team_id: int) -> dict:
    body = await read_json(request)
    check_messages(body.get("messages"))
    messages = [{"role": m["role"], "content": m["content"]} for m in body["messages"]]
    await request.app.state.teams.get(team_id)
    version = await request.app.state.prompts.add_version(
        team_id, text(body, "name"), messages, str(body.get("note") or "")[:500]
    )
    return {"version": version}


@router.post("/teams/{team_id}/prompts/{name}/promote")
async def promote(request: Request, team_id: int, name: str) -> dict:
    version = number(await read_json(request), "version")
    if version is None:
        raise bad_request("'version' is missing.")
    await request.app.state.prompts.promote(team_id, name, version)
    return {"name": name, "live_version": version}


@router.get("/teams/{team_id}/datasets")
async def list_datasets(request: Request, team_id: int) -> dict:
    rows = await request.app.state.teams.pool.fetch(
        "SELECT id, name, grader, items FROM datasets WHERE team_id = $1 ORDER BY name", team_id
    )
    return {"datasets": [{**row, "items": json.loads(row["items"])} for row in rows]}


@router.post("/teams/{team_id}/datasets")
async def create_dataset(request: Request, team_id: int) -> dict:
    body = await read_json(request)
    grader = body.get("grader", "exact")
    if grader not in ("exact", "contains", "json"):
        raise bad_request("'grader' must be exact, contains or json.")
    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise bad_request(f"'items' must be a list of 1 to {MAX_ITEMS} items.")
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("variables"), dict)
            or not isinstance(item.get("expected"), str)
        ):
            raise bad_request("Each item needs 'variables' (an object) and 'expected' (a text).")
    await request.app.state.teams.get(team_id)
    try:
        dataset_id = await request.app.state.teams.pool.fetchval(
            """INSERT INTO datasets (team_id, name, grader, items) VALUES ($1, $2, $3, $4)
               RETURNING id""",
            team_id,
            text(body, "name"),
            grader,
            json.dumps([{"variables": i["variables"], "expected": i["expected"]} for i in items]),
        )
    except asyncpg.UniqueViolationError:
        raise bad_request("A dataset with this name already exists.") from None
    return {"id": dataset_id}


@router.post("/teams/{team_id}/evals")
async def start_eval(request: Request, team_id: int) -> dict:
    """Body: {"prompt": name, "dataset": name, "versions": [1, 2], "models": [two or more]}"""
    state = request.app.state
    body = await read_json(request)
    versions, models = body.get("versions"), body.get("models")
    known = {m.name for m in state.settings.models}
    if (
        not isinstance(versions, list)
        or not 1 <= len(versions) <= 4
        or not all(type(v) is int and 0 < v < 2**31 for v in versions)
    ):
        raise bad_request("'versions' must be a list of 1 to 4 version numbers.")
    if not isinstance(models, list) or not models or not all(m in known for m in models):
        raise bad_request(f"'models' must be a list of: {', '.join(sorted(known))}.")
    versions, models = sorted(set(versions)), sorted(set(models))

    team = await state.teams.get(team_id)
    dataset = await state.teams.pool.fetchrow(
        "SELECT id, grader, items FROM datasets WHERE team_id = $1 AND name = $2",
        team_id,
        text(body, "dataset"),
    )
    if dataset is None:
        raise not_found("No dataset with this name.")
    items = json.loads(dataset["items"])
    name = text(body, "prompt")
    prompts = [await state.prompts.get(team_id, name, v) for v in versions]
    for prompt in prompts:
        for item in items:
            render(prompt, item["variables"])  # find a missing variable now, not half way
    run_id = await state.teams.pool.fetchval(
        """INSERT INTO eval_runs (prompt_id, dataset_id, versions, models)
           SELECT id, $3, $4, $5 FROM prompts WHERE team_id = $1 AND name = $2 RETURNING id""",
        team_id,
        name,
        dataset["id"],
        versions,
        models,
    )
    state.evals.start(run_id, team, prompts, models, items, dataset["grader"])
    return {"id": run_id}


@router.get("/teams/{team_id}/evals")
async def list_evals(request: Request, team_id: int) -> dict:
    rows = await request.app.state.teams.pool.fetch(
        """SELECT r.id, p.name AS prompt, d.name AS dataset, r.versions, r.models, r.status,
                  r.created_at
           FROM eval_runs r JOIN prompts p ON p.id = r.prompt_id
                            JOIN datasets d ON d.id = r.dataset_id
           WHERE p.team_id = $1 ORDER BY r.id DESC LIMIT 50""",
        team_id,
    )
    return {"evals": [dict(row) for row in rows]}


@router.get("/teams/{team_id}/evals/{run_id}")
async def get_eval(request: Request, team_id: int, run_id: int) -> dict:
    pool = request.app.state.teams.pool
    run = await pool.fetchrow(
        """SELECT r.id, p.name AS prompt, r.status FROM eval_runs r
           JOIN prompts p ON p.id = r.prompt_id WHERE r.id = $1 AND p.team_id = $2""",
        run_id,
        team_id,
    )
    if run is None:
        raise not_found("No eval run with this id.")
    summary = await read_eval(pool, run_id)
    results = await pool.fetch(
        """SELECT version, model, item, output, passed, latency_ms, cost_inr::float8, error
           FROM eval_results WHERE run_id = $1 ORDER BY item, version, model""",
        run_id,
    )
    return {**run, "summary": summary, "results": [dict(r) for r in results]}


async def read_eval(pool: asyncpg.Pool, run_id: int) -> list[dict]:
    """One row for each prompt version on each model. A failed call counts as a wrong answer."""
    rows = await pool.fetch(
        """SELECT version, model, count(*) AS items, avg(passed::int)::float8 AS accuracy,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
                  percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms,
                  sum(cost_inr)::float8 AS cost_inr, count(error) AS errors
           FROM eval_results WHERE run_id = $1 GROUP BY version, model ORDER BY version, model""",
        run_id,
    )
    return [dict(row) for row in rows]
