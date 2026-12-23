"""A hard stop on what the gateway may spend with one provider, in total, over all time.

Before a call we add the most it could cost. If that would pass the cap, the call is not made.
After the call we swap that for the real cost. If we never learn the real cost, the higher
number stays, so a mistake can only stop us too early.

This lives in Postgres and not in Redis, because losing it would lift the cap.
"""

import asyncio
import logging
import math

import asyncpg

from .config import Model
from .providers import ProviderError

log = logging.getLogger("gateway.spend_cap")

MICRO = 1_000_000


class SpendCap:
    def __init__(self, pool: asyncpg.Pool, provider: str, cap_usd: float):
        self.pool = pool
        self.provider = provider
        self.cap = round(cap_usd * MICRO)
        self.settling: set[asyncio.Task] = set()

    async def hold(self, body: bytes, reply_tokens: int, model: Model) -> int:
        """Reserve the most this call could cost, in micro-dollars, or refuse it."""
        # A token is at least one byte, so the size of the request is a safe upper limit.
        micro = math.ceil(model.usd(len(body), reply_tokens) * MICRO)
        try:
            # One statement, so two calls at once cannot both take the last of the money.
            row = await self.pool.fetchrow(
                """INSERT INTO provider_spend AS s (provider, micro_usd)
                   SELECT $1::text, $2::bigint WHERE $2::bigint <= $3::bigint
                   ON CONFLICT (provider) DO UPDATE SET micro_usd = s.micro_usd + $2
                   WHERE s.micro_usd + $2 <= $3 RETURNING micro_usd""",
                self.provider,
                micro,
                self.cap,
            )
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
            # Unlike the team limits, this fails closed: another provider can answer.
            reason = f"spending cap not checked: {type(exc).__name__}"
            raise ProviderError(f"{self.provider}: {reason}", usage={}) from exc
        if row is None:
            raise ProviderError(f"{self.provider}: spending cap reached", usage={})
        return micro

    def settle(self, held: int, usage: dict | None, model: Model) -> None:
        """Swap the held money for the real cost. No usage means the call cost nothing."""
        usage = usage or {}
        cost = usage.get("cost")  # fal reports the real price in dollars
        if type(cost) not in (int, float) or cost < 0:
            cost = model.usage_usd(usage)
        task = asyncio.create_task(self._add(math.ceil(cost * MICRO) - held))
        self.settling.add(task)
        task.add_done_callback(self.settling.discard)

    async def _add(self, micro: int) -> None:
        try:
            await self.pool.execute(
                "UPDATE provider_spend SET micro_usd = micro_usd + $2 WHERE provider = $1",
                self.provider,
                micro,
            )
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
            log.error("the held cost stays counted: %s", type(exc).__name__)

    async def drain(self) -> None:
        await asyncio.gather(*self.settling)
