"""What the dashboard shows: speed, errors, spend and single requests, read from the traces table."""

import json
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, Query, Request

from .admin import require_reader

# The gateway did its job here by saying no, so these are not failures.
REFUSED = [
    "rate_limit_exceeded",
    "budget_exceeded",
    "token_budget_exceeded",
    "eval_daily_limit",
    "blocked_topic",
    "invalid_request",
]
# Eval and shadow calls count as spend, but would distort the speed that real callers see.
SUMMARY = """
    count(t.id) AS requests,
    count(t.id) FILTER (WHERE t.error_code = ANY($1)) AS refused,
    count(t.id) FILTER (WHERE t.status IN ('error', 'interrupted')
                        AND t.error_code <> ALL($1)) AS failed,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY t.latency_ms)
        FILTER (WHERE t.status = 'ok' AND t.policy NOT IN ('eval', 'shadow')) AS p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY t.latency_ms)
        FILTER (WHERE t.status = 'ok' AND t.policy NOT IN ('eval', 'shadow')) AS p95_ms,
    COALESCE(sum(t.cost_inr), 0)::float8 AS cost_inr,
    COALESCE(sum(t.prompt_tokens + t.completion_tokens), 0) AS tokens
"""

CAP_MARGIN = 10_000  # micro-dollars. With less than a cent left, most calls are refused.

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_reader)])


@router.get("/metrics")
async def metrics(request: Request, hours: Annotated[int, Query(ge=1, le=720)] = 24) -> dict:
    state = request.app.state
    data = await read_metrics(state.teams.pool, hours)
    spent = dict(await state.teams.pool.fetch("SELECT provider, micro_usd FROM provider_spend"))
    data["caps"] = [
        {"provider": name, "spent_usd": spent.get(name, 0) / 1e6, "cap_usd": cap.cap / 1e6}
        for name, cap in state.caps.items()
    ]
    data["providers"] = await read_providers(state, hours, spent)
    return data


async def read_providers(state, hours: int, spent: dict[str, int]) -> list[dict]:
    """How each provider is doing. The state is right now; the numbers cover the whole period.

    Left out: chaos tests, evals, shadow copies, skipped providers, and mistakes by the caller. None of them say
    anything about the provider's health for real traffic.
    """
    rows = await state.teams.pool.fetch(
        """SELECT c->>'provider' AS name, count(*) AS calls,
                  count(*) FILTER (WHERE c->>'error' IS NOT NULL) AS failed,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY (c->>'ms')::float8)
                      FILTER (WHERE c->>'error' IS NULL) AS p50_ms,
                  (array_agg(c->>'error' IS NULL ORDER BY t.created_at DESC, n DESC))[1] AS last_ok
           FROM traces t, jsonb_array_elements(t.calls) WITH ORDINALITY AS x (c, n)
           WHERE t.created_at > now() - make_interval(hours => $1)
                 AND t.policy NOT IN ('eval', 'shadow')
                 AND t.error_code IS DISTINCT FROM 'invalid_request'
                 AND COALESCE(c->>'error', '') NOT LIKE '%chaos header'
                 AND c->'skipped' IS NULL
           GROUP BY 1""",
        hours,
    )
    numbers = {row["name"]: dict(row) for row in rows}
    unused = {"calls": 0, "failed": 0, "p50_ms": None, "last_ok": None}
    providers = [
        {**unused, **numbers.get(name, {}), "name": name} for name in state.router.providers
    ]
    for provider in providers:
        provider["state"] = provider_state(state, provider, spent)
    return providers


def provider_state(state, provider: dict, spent: dict[str, int]) -> str:
    name = provider["name"]
    cap = state.caps.get(name)
    if cap and cap.cap - spent.get(name, 0) < CAP_MARGIN:
        return "spent"  # our own spending cap is used up
    breaker = state.router.breakers.get(name)
    if breaker and breaker.retry_at is not None:
        return "paused"  # the circuit breaker is open
    return {None: "unused", False: "failing", True: "working"}[provider["last_ok"]]


async def read_metrics(pool: asyncpg.Pool, hours: int) -> dict:
    total = await pool.fetchrow(
        f"""SELECT {SUMMARY},
                   count(*) FILTER (WHERE cache_hit) AS cache_hits,
                   count(*) FILTER (WHERE cache_hit IS NOT NULL) AS cache_lookups,
                   count(*) FILTER (WHERE fell_back) AS fell_back
            FROM traces t WHERE created_at > now() - make_interval(hours => $2)""",
        REFUSED,
        hours,
    )
    # 24 equal steps. generate_series keeps the quiet ones, so gaps in traffic show as gaps.
    steps = await pool.fetch(
        f"""SELECT s.start, {SUMMARY}
            FROM generate_series(now() - make_interval(hours => $2),
                                 now() - make_interval(secs => $3),
                                 make_interval(secs => $3)) AS s (start)
            LEFT JOIN traces t ON t.created_at >= s.start
                              AND t.created_at < s.start + make_interval(secs => $3)
            GROUP BY s.start ORDER BY s.start""",
        REFUSED,
        hours,
        hours * 3600 / 24,
    )
    by_team = await pool.fetch(
        f"""SELECT teams.name, teams.budget_inr::float8, {SUMMARY}
            FROM traces t JOIN teams ON teams.id = t.team_id
            WHERE t.created_at > now() - make_interval(hours => $2)
            GROUP BY teams.id ORDER BY cost_inr DESC, requests DESC""",
        REFUSED,
        hours,
    )
    by_model = await pool.fetch(
        f"""SELECT t.model AS name, {SUMMARY} FROM traces t
            WHERE t.created_at > now() - make_interval(hours => $2) AND t.model IS NOT NULL
                  AND t.cache_hit IS NOT TRUE
            GROUP BY t.model ORDER BY requests DESC""",
        REFUSED,
        hours,
    )
    return {
        "total": dict(total),
        "steps": [dict(row) for row in steps],
        "teams": [dict(row) for row in by_team],
        "models": [dict(row) for row in by_model],
    }


@router.get("/traces")
async def traces(
    request: Request,
    team: str = "",
    only: Annotated[str, Query(pattern="^(all|problems|fell_back|cached)$")] = "all",
    find: str = "",
) -> dict:
    """The latest 100 requests. `find` matches the start of a trace id."""
    return {"traces": await read_traces(request.app.state.teams.pool, team, only, find)}


async def read_traces(
    pool: asyncpg.Pool, team: str = "", only: str = "all", find: str = "", limit: int = 100
) -> list[dict]:
    rows = await pool.fetch(
        """SELECT t.*, t.cost_inr::float8 AS cost_inr, teams.name AS team
           FROM traces t JOIN teams ON teams.id = t.team_id
           WHERE ($1 = '' OR teams.name = $1) AND ($3 = '' OR t.id::text LIKE $3 || '%')
             AND CASE $2 WHEN 'problems' THEN t.status <> 'ok'
                         WHEN 'fell_back' THEN t.fell_back
                         WHEN 'cached' THEN t.cache_hit IS TRUE
                         ELSE TRUE END
           ORDER BY t.created_at DESC LIMIT $4""",
        team,
        only,
        find.strip().replace("%", ""),
        limit,
    )
    return [
        {
            **row,
            "calls": json.loads(row["calls"]),
            "redactions": json.loads(row["redactions"]),
            "refused": row["error_code"] in REFUSED,
        }
        for row in rows
    ]
