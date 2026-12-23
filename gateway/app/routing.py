"""Decides which models to try, in order, and moves to the next one when a provider fails."""

import asyncio
import logging
import random
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TypeVar

from .breaker import CircuitBreaker
from .config import Model
from .errors import all_providers_failed, bad_request
from .providers import Provider, ProviderError, has_answer

log = logging.getLogger("gateway.routing")
T = TypeVar("T")

MAX_RETRIES = 1  # on the same provider, before moving to the next
BACKOFF_SECONDS = 0.2
MAX_RETRY_AFTER = 1.0

POLICIES = {
    # Replies usually cost more than prompts, so price is input plus output.
    "cheapest": lambda m: m.input_usd_per_million + m.output_usd_per_million,
    "fastest": lambda m: m.speed_rank,
    "best_quality": lambda m: m.quality_rank,
}


def plan_route(models: list[Model], requested: str, policy: str) -> list[Model]:
    """The requested model first if we know it, then the rest in the team's policy order."""
    ordered = sorted(models, key=POLICIES[policy])
    # sorted() is stable: the exact match moves to the front, the others keep their order.
    return sorted(ordered, key=lambda m: m.name != requested)


def parse_chaos(header: str | None) -> set[str]:
    """Read 'fail-provider=<name>' from the X-Tomato-Chaos header. Several names need commas."""
    key, _, names = (header or "").partition("=")
    return (
        {name.strip().lower() for name in names.split(",")}
        if key.strip().lower() == "fail-provider"
        else set()
    )


class Router:
    def __init__(self, providers: dict[str, Provider], models: list[Model]):
        self.providers = providers
        self.models = models
        self.breakers: defaultdict[str, CircuitBreaker] = defaultdict(CircuitBreaker)

    # In the methods below, every provider call is added to `calls`, which ends up in the trace.
    # A provider that the breaker skips is added too, so that the trace shows why another answered.

    async def complete(
        self,
        request: dict,
        policy: str,
        failing: set[str],
        calls: list[dict],
        only: str | None = None,
    ) -> tuple[dict, Model]:
        """`only` names the one model to use, with no fallback."""

        async def call(model: Model) -> dict:
            return await self.providers[model.provider].complete(request, model)

        reply, model, _ = await self._first_success(request, policy, failing, calls, call, only)
        return reply, model

    async def stream(
        self, request: dict, policy: str, failing: set[str], calls: list[dict]
    ) -> tuple[dict, AsyncIterator[dict], Model]:
        """Return the first chunk, the rest of the stream, and who served it.

        We can only switch provider before the client has seen anything. So we wait here until
        the model has really started its answer, and the caller sends nothing until this returns.
        """

        async def call(model: Model) -> tuple[dict, AsyncIterator[dict]]:
            provider = self.providers[model.provider]
            chunks = provider.stream(request, model)
            waiting: list[dict] = []
            async for chunk in chunks:
                waiting.append(chunk)
                if any(has_answer(c.get("delta")) for c in chunk.get("choices") or []):
                    return waiting[0], _join(waiting[1:], chunks)
            raise provider.empty_answer(next((c["usage"] for c in waiting if c.get("usage")), None))

        (first, chunks), model, breaker = await self._first_success(
            request, policy, failing, calls, call
        )
        return first, _report_break(chunks, breaker), model

    async def _first_success(
        self,
        request: dict,
        policy: str,
        failing: set[str],
        calls: list[dict],
        call: Callable[[Model], Awaitable[T]],
        only: str | None = None,
    ) -> tuple[T, Model, CircuitBreaker]:
        models = [m for m in self.models if only in (None, m.name)]
        for model in plan_route(models, request["model"], policy):
            chaos = model.provider in failing
            # Chaos failures are not real, so they get their own breaker. Otherwise one team's
            # test would cut every other team off from a healthy provider.
            # The same goes for evals and shadow copies, which name the `only` model to use.
            lane = ":chaos" if chaos else ":background" if only else ""
            breaker = self.breakers[model.provider + lane]

            for retry in range(MAX_RETRIES + 1):
                if not breaker.allow():
                    log.info("breaker open, skipping %s", model.provider)
                    if retry == 0:  # otherwise its failed call is already in the list
                        skip = {"provider": model.provider, "model": model.name, "skipped": True}
                        reason = f"{model.provider}: skipped, the circuit breaker is open"
                        calls.append({**skip, "error": reason, "ms": None})
                    break
                record = {"provider": model.provider, "model": model.name, "error": None}
                calls.append(record)
                started = time.perf_counter()
                try:
                    if chaos:
                        raise ProviderError(f"{model.provider}: chaos header", retryable=True)
                    result = await call(model)
                    breaker.success()
                    return result, model, breaker
                except ProviderError as exc:
                    # Log the error only. Prompts must never reach the logs.
                    log.warning("provider attempt failed: %s", exc)
                    record["error"] = str(exc)
                    if exc.caller_fault:
                        raise bad_request("The provider rejected this request as invalid.") from exc
                    if exc.usage is None:
                        breaker.failure()
                    else:
                        breaker.success()  # the provider is up, it just had nothing to say
                        record["usage"] = exc.usage
                    delay = retry_delay(exc, retry)
                    if delay is None:
                        break
                finally:
                    record["ms"] = round((time.perf_counter() - started) * 1000, 2)
                await asyncio.sleep(delay)
        raise all_providers_failed()


def retry_delay(exc: ProviderError, retry: int) -> float | None:
    """Seconds to wait before trying the same provider again, or None to move to the next one."""
    if not exc.retryable or retry >= MAX_RETRIES:
        return None
    if exc.retry_after is not None:
        # Another provider can answer sooner than a long wait.
        return exc.retry_after if exc.retry_after <= MAX_RETRY_AFTER else None
    # The wait doubles each time. The random part stops many callers retrying in step.
    return BACKOFF_SECONDS * 2**retry * random.uniform(0.5, 1.5)


async def _join(waiting: list[dict], chunks: AsyncIterator[dict]) -> AsyncIterator[dict]:
    try:
        for chunk in waiting:
            yield chunk
        async for chunk in chunks:
            yield chunk
    finally:
        await chunks.aclose()


async def _report_break(
    chunks: AsyncIterator[dict], breaker: CircuitBreaker
) -> AsyncIterator[dict]:
    """Pass chunks through, and tell the breaker if the stream breaks part way."""
    try:
        async for chunk in chunks:
            yield chunk
    except ProviderError:
        breaker.failure()
        raise
    finally:
        await chunks.aclose()
