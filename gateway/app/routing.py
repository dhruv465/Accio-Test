"""Decides which models to try, in order, and moves to the next one when a provider fails."""

import asyncio
import logging
import random
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from .breaker import CircuitBreaker
from .config import Model
from .errors import all_providers_failed, bad_request
from .providers import Provider, ProviderError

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


@dataclass
class Routed:
    model: Model
    attempts: int  # provider calls made, retries included. 1 means the first call worked


def plan_route(models: list[Model], requested: str, policy: str) -> list[Model]:
    """The requested model first if we know it, then the rest in the team's policy order."""
    ordered = sorted(models, key=POLICIES[policy])
    # sorted() is stable: the exact match moves to the front, the others keep their order.
    return sorted(ordered, key=lambda m: m.name != requested)


def parse_chaos(header: str | None) -> set[str]:
    """Read 'fail-provider=<name>' from the X-Tomato-Chaos header."""
    key, _, name = (header or "").partition("=")
    return {name.strip().lower()} if key.strip().lower() == "fail-provider" else set()


class Router:
    def __init__(self, providers: dict[str, Provider], models: list[Model]):
        self.providers = providers
        self.models = models
        self.breakers: defaultdict[str, CircuitBreaker] = defaultdict(CircuitBreaker)

    async def complete(self, request: dict, policy: str, failing: set[str]) -> tuple[dict, Routed]:
        async def call(model: Model) -> dict:
            return await self.providers[model.provider].complete(request, model.name)

        reply, routed, _ = await self._first_success(request, policy, failing, call)
        return reply, routed

    async def stream(
        self, request: dict, policy: str, failing: set[str]
    ) -> tuple[dict, AsyncIterator[dict], Routed]:
        """Return the first chunk, the rest of the stream, and who served it.

        We can only switch provider before the client has seen anything. So we wait for the
        first chunk here, and the caller sends nothing until this returns.
        """

        async def call(model: Model) -> tuple[dict, AsyncIterator[dict]]:
            chunks = self.providers[model.provider].stream(request, model.name)
            try:
                return await anext(chunks), chunks
            except StopAsyncIteration:
                raise ProviderError(f"{model.provider}: empty stream") from None

        (first, chunks), routed, breaker = await self._first_success(request, policy, failing, call)
        return first, _report_break(chunks, breaker), routed

    async def _first_success(
        self, request: dict, policy: str, failing: set[str], call: Callable[[Model], Awaitable[T]]
    ) -> tuple[T, Routed, CircuitBreaker]:
        attempts = 0
        for model in plan_route(self.models, request["model"], policy):
            chaos = model.provider in failing
            # Chaos failures are not real, so they get their own breaker. Otherwise one team's
            # test would cut every other team off from a healthy provider.
            breaker = self.breakers[f"{model.provider}:chaos" if chaos else model.provider]

            for retry in range(MAX_RETRIES + 1):
                if not breaker.allow():
                    log.info("breaker open, skipping %s", model.provider)
                    break
                attempts += 1
                try:
                    if chaos:
                        raise ProviderError(f"{model.provider}: chaos header", retryable=True)
                    result = await call(model)
                    breaker.success()
                    return result, Routed(model, attempts), breaker
                except ProviderError as exc:
                    # Log the error only. Prompts must never reach the logs.
                    log.warning("provider attempt failed: %s", exc)
                    if exc.caller_fault:
                        raise bad_request("The provider rejected this request as invalid.") from exc
                    breaker.failure()
                    delay = retry_delay(exc, retry)
                    if delay is None:
                        break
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
