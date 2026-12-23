"""Compares prompt versions across models on a dataset: accuracy, speed and cost.

Every combination answers every item. Each call is pinned to one model with no fallback, because
an answer from another model would spoil the comparison. The team pays, as for any request.
"""

import asyncio
import json
from dataclasses import replace

import asyncpg

from .errors import GatewayError
from .limits import Limits
from .pii import redact_request
from .prompts import PromptVersion, render
from .routing import Router
from .teams import Team
from .traces import Trace, TraceQueue

PARALLEL = 4
# Seconds. Free provider plans allow few requests per minute, and an open breaker needs 30.
RETRY_WAITS = [5, 35]


def grade(grader: str, output: str, expected: str) -> bool:
    if grader == "json":
        try:
            return json.loads(output) == json.loads(expected)
        except ValueError:
            return False
    output, expected = (" ".join(s.split()).casefold() for s in (output, expected))
    if grader == "contains":
        return expected in output
    return output.strip(" .!\"'") == expected.strip(" .!\"'")


class EvalRunner:
    def __init__(
        self,
        pool: asyncpg.Pool,
        router: Router,
        limits: Limits,
        traces: TraceQueue,
        inr_per_usd: float,
    ):
        self.pool = pool
        self.router = router
        self.limits = limits
        self.traces = traces
        self.inr_per_usd = inr_per_usd
        self.running: set[asyncio.Task] = set()

    async def fail_unfinished(self) -> None:
        """At startup: a run that was cut off by a restart will never finish."""
        await self.pool.execute("UPDATE eval_runs SET status = 'failed' WHERE status = 'running'")

    def start(
        self,
        run_id: int,
        team: Team,
        prompts: list[PromptVersion],
        models: list[str],
        items: list[dict],
        grader: str,
    ) -> None:
        jobs = [
            (prompt, model, number, item)
            for number, item in enumerate(items)
            for prompt in prompts
            for model in models
        ]
        task = asyncio.create_task(self._run(run_id, team, jobs, grader))
        self.running.add(task)
        task.add_done_callback(self.running.discard)

    async def _run(self, run_id: int, team: Team, jobs: list[tuple], grader: str) -> None:
        slots = asyncio.Semaphore(PARALLEL)

        async def one(job: tuple) -> None:
            async with slots:
                await self._answer(run_id, team, *job, grader)

        status = "failed"
        try:
            async with asyncio.TaskGroup() as group:
                for job in jobs:
                    group.create_task(one(job))
            status = "done"
        finally:
            await self.pool.execute(
                "UPDATE eval_runs SET status = $2, finished_at = now() WHERE id = $1",
                run_id,
                status,
            )

    async def _answer(
        self,
        run_id: int,
        team: Team,
        prompt: PromptVersion,
        model: str,
        number: int,
        item: dict,
        grader: str,
    ) -> None:
        body = {"model": model, "messages": render(prompt, item["variables"]), "temperature": 0}
        body, redactions = redact_request(body, team.hide_people)
        trace = Trace(team.id, model, "eval", False, redactions=redactions)
        trace.prompt_name, trace.prompt_version = prompt.name, prompt.version
        output = error = hold = None
        try:
            # The budget applies. The per-minute limit does not, as it belongs to a key.
            hold = await self.limits.admit(replace(team, rpm=None), body, trace.id)
            reply, used = await self._complete(body, model, trace)
            trace.served_by(used)
            trace.add_usage(reply.get("usage"), used, self.inr_per_usd)
            trace.status = "ok"
            output = reply["choices"][0].get("message", {}).get("content") or ""
        except GatewayError as exc:
            trace.status = "error"
            error = trace.error_code = exc.body["error"]["code"]
        finally:
            trace.add_empty_answers(self.router.models, self.inr_per_usd)
            if hold:
                tokens = (trace.prompt_tokens or 0) + (trace.completion_tokens or 0)
                self.limits.settle(hold, trace.cost_inr or 0, tokens)
            self.traces.finish(trace)
        await self.pool.execute(
            """INSERT INTO eval_results VALUES ($1, $2, $3, $4, $5, $6, $7, $8::float8::numeric, $9)""",
            run_id,
            prompt.version,
            model,
            number,
            output,
            output is not None and grade(grader, output, item["expected"]),
            # The time of the call that worked, without earlier tries and waits.
            trace.calls[-1]["ms"] if output is not None else None,
            trace.cost_inr or 0,
            error,
        )

    async def _complete(self, body: dict, model: str, trace: Trace):
        for wait in [*RETRY_WAITS, None]:
            try:
                return await self.router.complete(body, "cheapest", set(), trace.calls, only=model)
            except GatewayError as exc:
                if wait is None or exc.status != 502:
                    raise
                await asyncio.sleep(wait)
