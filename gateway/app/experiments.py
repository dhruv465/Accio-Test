"""Compares two models on a team's real traffic.

ab      Some callers get model B and the rest get model A. Both answers are real.
shadow  Everyone gets the normal answer. A copy of some requests also goes to model B in the
        background, and its answer is only measured, never sent to anyone.

Only requests that leave the choice of model to us take part.
"""

import asyncio
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any

import asyncpg
import numpy as np
from fastapi import APIRouter, Depends, Request

from .admin import not_found, read_json, require_reader
from .embeddings import Embedder
from .errors import GatewayError, bad_request
from .limits import Limits
from .metrics import REFUSED
from .routing import Router
from .teams import Team
from .traces import Trace, TraceQueue

log = logging.getLogger("gateway.experiments")

CACHE_SECONDS = 10
MAX_SHADOWS = 20  # copies running at once. More are skipped, so a slow model cannot pile them up.
COMPARED_CHARACTERS = 400  # the embedding model reads short texts


@dataclass(frozen=True)
class Experiment:
    id: int
    kind: str
    model_a: str | None
    model_b: str
    percent: int

    def picks_b(self, who: str) -> bool:
        """The same `who` always gets the same answer, so a person does not switch back and forth."""
        digest = hashlib.sha256(f"{self.id}:{who}".encode()).digest()
        return int.from_bytes(digest[:4]) % 100 < self.percent


class Experiments:
    def __init__(
        self,
        pool: asyncpg.Pool,
        router: Router,
        limits: Limits,
        traces: TraceQueue,
        embedder: Embedder,
        inr_per_usd: float,
    ):
        self.pool = pool
        self.router = router
        self.limits = limits
        self.traces = traces
        self.embedder = embedder
        self.inr_per_usd = inr_per_usd
        self.cache: dict[int, tuple[float, Experiment | None]] = {}
        self.shadows: set[asyncio.Task] = set()

    async def running(self, team_id: int) -> Experiment | None:
        cached = self.cache.get(team_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            row = await self.pool.fetchrow(
                """SELECT id, kind, model_a, model_b, percent FROM experiments
                   WHERE team_id = $1 AND ended_at IS NULL""",
                team_id,
            )
        except (asyncpg.PostgresError, OSError) as exc:
            # A comparison is never worth failing a request for.
            log.warning("could not look up the experiment: %s", type(exc).__name__)
            return None
        experiment = Experiment(**row) if row else None
        self.cache[team_id] = (time.monotonic() + CACHE_SECONDS, experiment)
        return experiment

    async def assign(self, team: Team, body: dict, trace: Trace) -> tuple[dict, str | None]:
        """Return the request to send, and the model that should get a shadow copy, if any."""
        if any(body["model"] == m.name for m in self.router.models):
            return body, None  # the caller chose a model
        experiment = await self.running(team.id)
        if experiment is None:
            return body, None
        user = body.get("user")
        picked = experiment.picks_b(user if isinstance(user, str) and user else trace.id)
        if experiment.kind == "ab":
            trace.experiment_id, trace.variant = experiment.id, "b" if picked else "a"
            # Naming the model puts it first in line, and keeps the two groups apart in the cache.
            return {**body, "model": experiment.model_b if picked else experiment.model_a}, None
        if not picked:
            return body, None
        trace.experiment_id, trace.variant = experiment.id, "a"
        return body, experiment.model_b

    def shadow(self, team: Team, body: dict, model: str, real: Trace, answer: str) -> None:
        """Runs in the background, after the real answer is done."""
        if real.cache_hit or len(self.shadows) >= MAX_SHADOWS:
            return
        task = asyncio.create_task(self._shadow(team, body, model, real, answer))
        self.shadows.add(task)
        task.add_done_callback(self.shadows.discard)

    async def _shadow(self, team: Team, body: dict, model: str, real: Trace, answer: str) -> None:
        body = {k: v for k, v in body.items() if k != "stream_options"}
        body |= {"model": model, "stream": False}
        trace = Trace(team.id, model, "shadow", False, redactions=real.redactions)
        trace.experiment_id, trace.variant = real.experiment_id, "b"
        hold = None
        try:
            # The team pays, so its budget applies. The per-minute limit is for its own requests.
            hold = await self.limits.admit(replace(team, rpm=None), body, trace.id)
            reply, used = await self.router.complete(
                body, team.routing_policy, set(), trace.calls, only=model
            )
            trace.served_by(used)
            trace.add_usage(reply.get("usage"), used, self.inr_per_usd)
            trace.status = "ok"
            trace.similarity = await self._similarity(answer, answer_text(reply))
        except GatewayError as exc:
            trace.status = "error"
            trace.error_code = exc.body["error"]["code"]
        finally:
            trace.add_empty_answers(self.router.models, self.inr_per_usd)
            if hold:
                tokens = (trace.prompt_tokens or 0) + (trace.completion_tokens or 0)
                self.limits.settle(hold, trace.cost_inr or 0, tokens)
            self.traces.finish(trace)

    async def _similarity(self, a: str, b: str) -> float | None:
        """1 means the same meaning. None if an answer has no text, such as a tool call."""
        if not a.strip() or not b.strip():
            return None
        vectors = [await self.embedder.embed(text[:COMPARED_CHARACTERS]) for text in (a, b)]
        if any(v is None for v in vectors):
            return None
        return round(float(np.dot(*vectors)), 3)

    async def drain(self) -> None:
        await asyncio.gather(*self.shadows)


def answer_text(reply: dict) -> str:
    content = (reply["choices"][0].get("message") or {}).get("content")
    return content if isinstance(content, str) else ""


# ---- The API ----

admin = APIRouter(prefix="/api/admin/teams/{team_id}", dependencies=[Depends(require_reader)])
public = APIRouter()


@admin.get("/experiments")
async def list_experiments(request: Request, team_id: int) -> dict:
    pool = request.app.state.teams.pool
    experiments = await pool.fetch(
        "SELECT * FROM experiments WHERE team_id = $1 ORDER BY id DESC LIMIT 20", team_id
    )
    rows = await pool.fetch(RESULTS, [e["id"] for e in experiments], REFUSED)
    return {
        "experiments": [
            {**e, "results": [dict(r) for r in rows if r["experiment_id"] == e["id"]]}
            for e in experiments
        ]
    }


# A cached answer says nothing about a model, so it is left out.
RESULTS = """
    SELECT t.experiment_id, t.variant, count(*) AS requests,
           count(*) FILTER (WHERE t.error_code = ANY($2)) AS refused,
           count(*) FILTER (WHERE t.status IN ('error', 'interrupted')
                            AND t.error_code <> ALL($2)) AS failed,
           count(*) FILTER (WHERE t.fell_back) AS fell_back,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY t.latency_ms)
               FILTER (WHERE t.status = 'ok') AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY t.latency_ms)
               FILTER (WHERE t.status = 'ok') AS p95_ms,
           (avg(t.cost_inr) FILTER (WHERE t.status = 'ok'))::float8 AS cost_inr,
           avg(t.similarity) AS similarity,
           count(f.good) AS ratings, count(*) FILTER (WHERE f.good) AS good
    FROM traces t LEFT JOIN feedback f ON f.trace_id = t.id AND f.team_id = t.team_id
    WHERE t.experiment_id = ANY($1) AND t.cache_hit IS NOT TRUE
    GROUP BY t.experiment_id, t.variant ORDER BY t.variant
"""


@admin.post("/experiments")
async def start_experiment(request: Request, team_id: int) -> dict:
    """Body: {"kind": "ab", "model_a", "model_b", "percent"} or {"kind": "shadow", "model_b", ...}"""
    state = request.app.state
    body = await read_json(request)
    kind, percent = body.get("kind"), body.get("percent", 50)
    models = {m.name for m in state.settings.models}
    if kind not in ("ab", "shadow"):
        raise bad_request("'kind' must be 'ab' or 'shadow'.")
    if type(percent) is not int or not 1 <= percent <= 100:
        raise bad_request("'percent' must be a whole number from 1 to 100.")
    model_a = body.get("model_a") if kind == "ab" else None
    wanted = [body.get("model_b")] + ([model_a] if kind == "ab" else [])
    if any(not isinstance(m, str) or m not in models for m in wanted) or len(set(wanted)) < len(
        wanted
    ):
        raise bad_request(f"Choose different models from: {', '.join(sorted(models))}.")
    await state.teams.get(team_id)  # 404 if there is no such team
    try:
        experiment_id = await state.teams.pool.fetchval(
            """INSERT INTO experiments (team_id, kind, model_a, model_b, percent)
               VALUES ($1, $2, $3, $4, $5) RETURNING id""",
            team_id,
            kind,
            model_a,
            body["model_b"],
            percent,
        )
    except asyncpg.UniqueViolationError:
        raise GatewayError(
            409, "Stop this team's running experiment first.", "invalid_request_error", "conflict"
        ) from None
    state.experiments.cache.pop(team_id, None)
    return {"id": experiment_id}


@admin.post("/experiments/{experiment_id}/stop")
async def stop_experiment(request: Request, team_id: int, experiment_id: int) -> dict:
    state = request.app.state
    stopped = await state.teams.pool.fetchval(
        """UPDATE experiments SET ended_at = now()
           WHERE id = $1 AND team_id = $2 AND ended_at IS NULL RETURNING id""",
        experiment_id,
        team_id,
    )
    if stopped is None:
        raise not_found("No running experiment with this id.")
    state.experiments.cache.pop(team_id, None)
    return {"id": stopped}


@public.post("/v1/feedback")
async def give_feedback(request: Request) -> dict[str, Any]:
    """Body: {"request_id": from the X-Request-Id header, "good": true or false}"""
    state = request.app.state
    team = await state.teams.authenticate(request.headers.get("authorization"))
    body = await read_json(request)
    try:
        trace_id = uuid.UUID(body.get("request_id"))
    except (ValueError, TypeError, AttributeError):
        raise bad_request("'request_id' must be the value of an X-Request-Id header.") from None
    if type(body.get("good")) is not bool:
        raise bad_request("'good' must be true or false.")
    # Stored with the team, so feedback on another team's request never counts.
    await state.teams.pool.execute(
        """INSERT INTO feedback (trace_id, team_id, good) VALUES ($1, $2, $3)
           ON CONFLICT (trace_id, team_id) DO UPDATE SET good = EXCLUDED.good""",
        trace_id,
        team.id,
        body["good"],
    )
    return {"request_id": str(trace_id), "good": body["good"]}
