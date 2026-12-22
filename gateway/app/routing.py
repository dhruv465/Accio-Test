"""Decides which models to try, in order, and moves to the next one when a provider fails."""

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass

from .config import Model
from .errors import all_providers_failed, bad_request
from .providers import Provider, ProviderError

log = logging.getLogger("gateway.routing")

POLICIES = {
    # Replies usually cost more than prompts, so price is input plus output.
    "cheapest": lambda m: m.input_usd_per_million + m.output_usd_per_million,
    "fastest": lambda m: m.speed_rank,
    "best_quality": lambda m: m.quality_rank,
}


@dataclass
class Routed:
    model: Model
    attempts: int  # 1 means the first choice worked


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

    def _handle_failure(self, exc: ProviderError) -> None:
        # Log the error only. Prompts must never reach the logs.
        log.warning("provider attempt failed: %s", exc)
        if exc.caller_fault:
            raise bad_request("The provider rejected this request as invalid.") from exc

    async def complete(self, request: dict, policy: str, failing: set[str]) -> tuple[dict, Routed]:
        route = plan_route(self.models, request["model"], policy)
        for attempt, model in enumerate(route, start=1):
            try:
                if model.provider in failing:
                    raise ProviderError(f"{model.provider}: chaos header")
                reply = await self.providers[model.provider].complete(request, model.name)
                return reply, Routed(model, attempt)
            except ProviderError as exc:
                self._handle_failure(exc)
        raise all_providers_failed()

    async def stream(
        self, request: dict, policy: str, failing: set[str]
    ) -> tuple[dict, AsyncIterator[dict], Routed]:
        """Return the first chunk, the rest of the stream, and who served it.

        We can only switch provider before the client has seen anything. So we wait for the
        first chunk here, and the caller sends nothing until this returns.
        """
        route = plan_route(self.models, request["model"], policy)
        for attempt, model in enumerate(route, start=1):
            try:
                if model.provider in failing:
                    raise ProviderError(f"{model.provider}: chaos header")
                chunks = self.providers[model.provider].stream(request, model.name)
                try:
                    first = await anext(chunks)
                except StopAsyncIteration:
                    raise ProviderError(f"{model.provider}: empty stream") from None
                return first, chunks, Routed(model, attempt)
            except ProviderError as exc:
                self._handle_failure(exc)
        raise all_providers_failed()
