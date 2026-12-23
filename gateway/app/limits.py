"""Rate limits and monthly budgets, kept in Redis so that parallel requests cannot race.

1. admit()  runs before the provider call. It checks the limits and holds an estimated cost.
2. settle() runs after the reply. It swaps the hold for the real cost.

Each step is one Lua script. Redis runs a script without interruption, so no two requests can
both see the last free slot. Money is counted in whole micro-rupees to avoid rounding drift.
"""

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .config import Model
from .errors import GatewayError
from .teams import Team

log = logging.getLogger("gateway.limits")

IST = timezone(timedelta(hours=5, minutes=30))
MICRO = 1_000_000
HOLD_SECONDS = 600  # a hold left behind by a crash frees itself after this
DEFAULT_REPLY_TOKENS = 1000  # assumed when the caller sets no maximum
NO_LIMIT = -1
SETTLE_WAITS = (0.5, 2)  # seconds to wait before each new try, if Redis does not answer

ADMIT = """
local rate_key, spend_key, holds_key, eval_key = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local id = ARGV[1]
local rpm, budget, token_budget = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local eval_cap, cost, tokens = tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000

-- Requests this key made in the last 60 seconds.
if rpm >= 0 then
  redis.call('ZREMRANGEBYSCORE', rate_key, '-inf', now - 60)
  if redis.call('ZCARD', rate_key) >= rpm then
    local oldest = redis.call('ZRANGE', rate_key, 0, 0, 'WITHSCORES')
    return {'rate_limit_exceeded', math.ceil(tonumber(oldest[2]) + 60 - now)}
  end
end

if eval_cap >= 0 and tonumber(redis.call('GET', eval_key) or 0) >= eval_cap then
  return {'eval_daily_limit', 0}
end

-- Spent so far, plus what running requests are holding.
redis.call('ZREMRANGEBYSCORE', holds_key, '-inf', now)
local used = tonumber(redis.call('HGET', spend_key, 'micro_inr') or 0)
local used_tokens = tonumber(redis.call('HGET', spend_key, 'tokens') or 0)
for _, hold in ipairs(redis.call('ZRANGE', holds_key, 0, -1)) do
  local held_cost, held_tokens = string.match(hold, ':(%d+):(%d+)$')
  used = used + tonumber(held_cost)
  used_tokens = used_tokens + tonumber(held_tokens)
end
if budget >= 0 and used >= budget then return {'budget_exceeded', 0} end
if token_budget >= 0 and used_tokens >= token_budget then return {'token_budget_exceeded', 0} end

if rpm >= 0 then
  redis.call('ZADD', rate_key, now, id)
  redis.call('EXPIRE', rate_key, 61)
end
redis.call('ZADD', holds_key, now + tonumber(ARGV[8]), id .. ':' .. cost .. ':' .. tokens)
redis.call('EXPIRE', holds_key, ARGV[8])
return {'ok', 0}
"""

SETTLE = """
local spend_key, holds_key, eval_key = KEYS[1], KEYS[2], KEYS[3]
-- After a timeout we cannot know if Redis ran this, so it is sent again. Count it only once.
if not redis.call('SET', KEYS[4], 1, 'NX', 'EX', 60) then return end
redis.call('ZREM', holds_key, ARGV[1])
redis.call('HINCRBY', spend_key, 'micro_inr', ARGV[2])
redis.call('HINCRBY', spend_key, 'tokens', ARGV[3])
redis.call('EXPIRE', spend_key, 5356800)  -- 62 days
if ARGV[4] == '1' then
  redis.call('INCRBY', eval_key, ARGV[2])
  redis.call('EXPIRE', eval_key, 172800)  -- 2 days
end
"""

MESSAGES = {
    "rate_limit_exceeded": "This key has reached its limit of {rpm} requests per minute.",
    "budget_exceeded": "This team has used its budget of ₹{budget_inr} for this month.",
    "token_budget_exceeded": "This team has used its {token_budget} tokens for this month.",
    "eval_daily_limit": "Test teams have reached their shared spending limit for today.",
}


@dataclass(frozen=True)
class Hold:
    member: str
    spend_key: str
    holds_key: str
    eval_key: str
    is_eval: bool


def estimate_prompt_tokens(request: dict) -> int:
    """About 4 characters per token. Only used for holds, and when no usage is reported."""
    text = json.dumps([request["messages"], request.get("tools")], ensure_ascii=False)
    return len(text) // 4 + 1


def estimate_reply_tokens(request: dict) -> int:
    limit = request.get("max_completion_tokens") or request.get("max_tokens")
    return limit if type(limit) is int and limit > 0 else DEFAULT_REPLY_TOKENS


def limit_error(code: str, retry_after: int, team: Team) -> GatewayError:
    type_ = "rate_limit_error" if code == "rate_limit_exceeded" else "insufficient_quota"
    error = GatewayError(429, MESSAGES[code].format(**vars(team)), type_, code)
    if code == "rate_limit_exceeded":
        error.headers["Retry-After"] = str(max(1, retry_after))
    else:
        # The OpenAI SDK retries every 429 unless told not to. A spent budget will not refill.
        error.headers["X-Should-Retry"] = "false"
    return error


class Limits:
    def __init__(
        self, redis: Redis, models: list[Model], inr_per_usd: float, eval_daily_inr: float
    ):
        self.admit_script = redis.register_script(ADMIT)
        self.settle_script = redis.register_script(SETTLE)
        self.eval_cap = int(eval_daily_inr * MICRO)
        # We do not know yet who will answer, so holds assume the dearest model.
        self.input_micro_inr = max((m.input_usd_per_million for m in models), default=0)
        self.input_micro_inr *= inr_per_usd
        self.output_micro_inr = max((m.output_usd_per_million for m in models), default=0)
        self.output_micro_inr *= inr_per_usd
        self.settling: set[asyncio.Task] = set()

    async def admit(self, team: Team, request: dict, request_id: str) -> Hold:
        """Raise a 429 if a limit is reached. Otherwise hold the estimated cost."""
        prompt, reply = estimate_prompt_tokens(request), estimate_reply_tokens(request)
        # Dollars per million tokens is the same number as micro-dollars per token.
        cost = math.ceil(prompt * self.input_micro_inr + reply * self.output_micro_inr)
        tokens = prompt + reply
        month = datetime.now(IST).strftime("%Y-%m")
        hold = Hold(
            member=f"{request_id}:{cost}:{tokens}",
            spend_key=f"spend:{team.id}:{month}",
            holds_key=f"holds:{team.id}",
            eval_key=f"eval-spend:{datetime.now(UTC):%Y-%m-%d}",
            is_eval=team.is_eval,
        )
        budget = NO_LIMIT if team.budget_inr is None else round(team.budget_inr * MICRO)
        try:
            code, retry_after = await self.admit_script(
                keys=[f"rate:{team.key_id}", hold.spend_key, hold.holds_key, hold.eval_key],
                args=[
                    request_id,
                    NO_LIMIT if team.rpm is None else team.rpm,
                    budget,
                    NO_LIMIT if team.token_budget is None else team.token_budget,
                    self.eval_cap if team.is_eval else NO_LIMIT,
                    cost,
                    tokens,
                    HOLD_SECONDS,
                ],
            )
        except (RedisError, OSError) as exc:
            # Choice: if Redis is down, let requests through rather than stop every team.
            log.error("limits are not being checked: %s", type(exc).__name__)
            return hold
        code = code.decode() if isinstance(code, bytes) else code
        if code != "ok":
            raise limit_error(code, retry_after, team)
        return hold

    def settle(self, hold: Hold, cost_inr: float, tokens: int) -> None:
        """Runs in the background. The hold keeps counting until this lands, so nothing slips by."""
        task = asyncio.create_task(self._settle(hold, math.ceil(cost_inr * MICRO), tokens))
        self.settling.add(task)  # asyncio only keeps weak references to tasks
        task.add_done_callback(self.settling.discard)

    async def _settle(self, hold: Hold, micro_inr: int, tokens: int) -> None:
        for wait in (*SETTLE_WAITS, None):
            try:
                await self.settle_script(
                    keys=[hold.spend_key, hold.holds_key, hold.eval_key, f"settled:{hold.member}"],
                    args=[hold.member, micro_inr, tokens, int(hold.is_eval)],
                )
                return
            except (RedisError, OSError) as exc:
                if wait is None:
                    name = type(exc).__name__
                    log.error("could not record %d micro-rupees: %s", micro_inr, name)
                    return
            await asyncio.sleep(wait)

    async def drain(self) -> None:
        await asyncio.gather(*self.settling)
