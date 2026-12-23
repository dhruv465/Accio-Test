"""What the dashboard shows: speed, errors, spend and single requests, read from the traces table."""

import json
from typing import Annotated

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
# Eval calls count as spend, but would distort the speed that real callers see.
SUMMARY = """
    count(t.id) AS requests,
    count(t.id) FILTER (WHERE t.error_code = ANY($1)) AS refused,
    count(t.id) FILTER (WHERE t.status IN ('error', 'interrupted')
                        AND t.error_code <> ALL($1)) AS failed,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY t.latency_ms)
        FILTER (WHERE t.status = 'ok' AND t.policy <> 'eval') AS p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY t.latency_ms)
        FILTER (WHERE t.status = 'ok' AND t.policy <> 'eval') AS p95_ms,
    COALESCE(sum(t.cost_inr), 0)::float8 AS cost_inr,
    COALESCE(sum(t.prompt_tokens + t.completion_tokens), 0) AS tokens
"""

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_reader)])


@router.get("/metrics")
async def metrics(request: Request, hours: Annotated[int, Query(ge=1, le=720)] = 24) -> dict:
    pool = request.app.state.teams.pool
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
    rows = await request.app.state.teams.pool.fetch(
        """SELECT t.*, t.cost_inr::float8 AS cost_inr, teams.name AS team
           FROM traces t JOIN teams ON teams.id = t.team_id
           WHERE ($1 = '' OR teams.name = $1) AND ($3 = '' OR t.id::text LIKE $3 || '%')
             AND CASE $2 WHEN 'problems' THEN t.status <> 'ok'
                         WHEN 'fell_back' THEN t.fell_back
                         WHEN 'cached' THEN t.cache_hit IS TRUE
                         ELSE TRUE END
           ORDER BY t.created_at DESC LIMIT 100""",
        team,
        only,
        find.strip().replace("%", ""),
    )
    return {
        "traces": [
            {**row, "calls": json.loads(row["calls"]), "redactions": json.loads(row["redactions"])}
            for row in rows
        ]
    }
