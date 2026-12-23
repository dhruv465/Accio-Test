"""Test hooks required by the contest. They return 404 unless EVAL_HOOKS_ENABLED is true."""

import json
import math
import secrets

from fastapi import APIRouter, Depends, Request

from .errors import GatewayError, bad_request


def require_enabled(request: Request) -> None:
    if not request.app.state.settings.eval_hooks_enabled:
        raise GatewayError(404, "Not found.", "invalid_request_error", "not_found")


router = APIRouter(prefix="/api/eval", dependencies=[Depends(require_enabled)])


@router.get("/providers")
async def providers(request: Request) -> dict:
    return {"providers": list(request.app.state.settings.providers)}


@router.post("/team")
async def create_team(request: Request) -> dict:
    raw = await request.body()
    try:
        body = json.loads(raw) if raw.strip() else {}
    except ValueError:
        raise bad_request("The body must be valid JSON.") from None
    if not isinstance(body, dict):
        raise bad_request("The body must be a JSON object.")

    rpm = body.get("rpm")
    if rpm is not None and (type(rpm) is not int or not 1 <= rpm <= 1_000_000):
        raise bad_request("'rpm' must be a whole number from 1 to 1000000.")

    budget = body.get("budget_inr")
    if budget is not None and (
        type(budget) not in (int, float) or not math.isfinite(budget) or not 0 <= budget <= 1e7
    ):
        raise bad_request("'budget_inr' must be a number from 0 to 10000000.")

    topics = body.get("blocked_topics") or []
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
        raise bad_request("'blocked_topics' must be a list of strings.")

    # Two extras of ours, so the cache can be tried with other settings.
    threshold = body.get("cache_threshold", 0.88)
    if type(threshold) not in (int, float) or not 0 <= threshold <= 1:
        raise bad_request("'cache_threshold' must be a number from 0 to 1.")
    ttl = body.get("cache_ttl_seconds", 3600)
    if type(ttl) is not int or not 0 <= ttl <= 86400:
        raise bad_request("'cache_ttl_seconds' must be a whole number from 0 to 86400.")

    _, api_key = await request.app.state.teams.create(
        name=f"eval-{secrets.token_hex(6)}",
        rpm=rpm,
        budget_inr=budget,
        blocked_topics=topics,
        is_eval=True,
        cache_threshold=threshold,
        cache_ttl_seconds=ttl,
    )
    return {"api_key": api_key}
