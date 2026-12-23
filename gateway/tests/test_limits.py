import asyncio

import pytest
from openai import AsyncOpenAI, RateLimitError
from redis.asyncio import Redis

from app import limits as limits_module
from app.limits import HOLD_SECONDS, MICRO
from app.main import app

from . import fake_provider
from .conftest import REDIS_URL

BODY = {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}
# What the fake provider's 11 + 7 tokens cost on groq, the cheapest model.
REAL_USD = (11 * 0.075 + 7 * 0.30) / 1_000_000


@pytest.fixture
async def redis(gateway_url):
    async with Redis.from_url(REDIS_URL, decode_responses=True) as client:
        await client.flushdb()
        yield client


@pytest.fixture
def new_team(http, redis):
    async def create(token_budget=None, **limits):
        key = (await http.post("/api/eval/team", json=limits)).json()["api_key"]
        if token_budget is not None:
            await app.state.teams.pool.execute(
                "UPDATE teams SET token_budget = $1 WHERE id = (SELECT max(id) FROM teams)",
                token_budget,
            )

        async def ask(**extra):
            headers = {"Authorization": f"Bearer {key}", "X-Tomato-Cache": "skip"}
            response = await http.post(
                "/v1/chat/completions", headers=headers, json={**BODY, **extra}
            )
            await app.state.limits.drain()
            return response

        ask.key = key
        return ask

    return create


async def spend(redis) -> dict:
    [key] = [k async for k in redis.scan_iter("spend:*")]
    return {k: int(v) for k, v in (await redis.hgetall(key)).items()}


async def test_requests_per_minute(new_team):
    ask = await new_team(rpm=3)
    assert [(await ask()).status_code for _ in range(4)] == [200, 200, 200, 429]
    response = await ask()
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    assert 1 <= int(response.headers["retry-after"]) <= 60
    assert len(fake_provider.seen) == 3  # a refused request never reaches a provider


async def test_rate_limit_holds_under_parallel_requests(new_team):
    ask = await new_team(rpm=10)
    codes = [r.status_code for r in await asyncio.gather(*[ask() for _ in range(40)])]
    assert (codes.count(200), codes.count(429)) == (10, 30)


async def test_rate_window_slides(new_team, redis):
    ask = await new_team(rpm=1)
    assert (await ask()).status_code == 200
    assert (await ask()).status_code == 429
    [key] = [k async for k in redis.scan_iter("rate:*")]
    [(member, score)] = await redis.zrange(key, 0, -1, withscores=True)
    await redis.zadd(key, {member: score - 60})
    assert (await ask()).status_code == 200


async def test_teams_do_not_share_limits(new_team):
    first, second = await new_team(rpm=1), await new_team(rpm=1)
    assert (await first()).status_code == 200
    assert (await second()).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
async def test_spend_matches_the_providers_token_counts(new_team, redis, stream):
    ask = await new_team(budget_inr=100)
    for _ in range(3):
        assert (await ask(stream=stream)).status_code == 200
    totals = await spend(redis)
    assert totals["tokens"] == 3 * 18
    expected = 3 * REAL_USD * app.state.settings.inr_per_usd * MICRO
    assert totals["micro_inr"] == pytest.approx(expected, abs=3)  # each request rounds up
    assert not [k async for k in redis.scan_iter("holds:*")]


async def test_budget_runs_out(new_team):
    # Enough for two requests: the second one starts with money left and uses it up.
    ask = await new_team(budget_inr=1.5 * REAL_USD * app.state.settings.inr_per_usd)
    assert [(await ask()).status_code for _ in range(3)] == [200, 200, 429]
    response = await ask()
    assert response.json()["error"]["code"] == "budget_exceeded"
    assert response.headers["x-should-retry"] == "false"


async def test_parallel_requests_cannot_overspend(new_team):
    ask = await new_team(budget_inr=0.0001)
    codes = [r.status_code for r in await asyncio.gather(*[ask() for _ in range(30)])]
    assert codes.count(200) == 1 and codes.count(429) == 29


async def test_zero_budget_blocks_everything(new_team):
    ask = await new_team(budget_inr=0)
    assert (await ask()).status_code == 429
    assert not fake_provider.seen


async def test_token_budget(new_team):
    ask = await new_team(token_budget=20)
    assert [(await ask()).status_code for _ in range(3)] == [200, 200, 429]
    assert (await ask()).json()["error"]["code"] == "token_budget_exceeded"


async def test_failed_request_costs_nothing_and_frees_its_hold(new_team, redis):
    fake_provider.modes.update(gemini="500", openai="500", groq="500")
    ask = await new_team(budget_inr=1)
    assert (await ask()).status_code == 502
    assert await spend(redis) == {"micro_inr": 0, "tokens": 0}
    assert not [k async for k in redis.scan_iter("holds:*")]


async def test_abandoned_hold_expires(new_team, redis):
    ask = await new_team(budget_inr=0.01)
    team = await app.state.teams.authenticate(f"Bearer {ask.key}")
    await app.state.limits.admit(team, BODY, "crashed-request")  # and it never settles
    assert (await ask()).status_code == 429
    holds = f"holds:{team.id}"
    [(member, score)] = await redis.zrange(holds, 0, -1, withscores=True)
    await redis.zadd(holds, {member: score - HOLD_SECONDS})
    assert (await ask()).status_code == 200


async def test_test_teams_share_a_daily_cap(new_team, monkeypatch):
    first, second = await new_team(), await new_team()
    monkeypatch.setattr(app.state.limits, "eval_cap", 1)
    assert (await first()).status_code == 200
    assert (await second()).json()["error"]["code"] == "eval_daily_limit"


async def test_sdk_sees_a_rate_limit_error(gateway_url, new_team):
    ask = await new_team(budget_inr=0)
    # max_retries is left at its default to prove the SDK does not retry a spent budget.
    async with AsyncOpenAI(base_url=f"{gateway_url}/v1", api_key=ask.key) as client:
        with pytest.raises(RateLimitError):
            await client.chat.completions.create(**BODY)


async def test_cost_is_counted_once_when_redis_is_slow_to_answer(new_team, redis, monkeypatch):
    monkeypatch.setattr(limits_module, "SETTLE_WAITS", (0, 0))
    ask = await new_team()
    script, tries = app.state.limits.settle_script, []

    async def slow(**call):
        tries.append(1)
        if len(tries) == 1:
            raise TimeoutError  # Redis never got it
        await script(**call)
        if len(tries) == 2:
            raise TimeoutError  # Redis did it, but the reply was lost

    monkeypatch.setattr(app.state.limits, "settle_script", slow)
    assert (await ask()).status_code == 200
    assert len(tries) == 3
    assert (await spend(redis))["tokens"] == 18


async def test_requests_pass_when_redis_is_down(new_team, monkeypatch):
    monkeypatch.setattr(limits_module, "SETTLE_WAITS", (0, 0))
    ask = await new_team(rpm=1)
    async with Redis.from_url("redis://127.0.0.1:1") as dead:
        limits = app.state.limits
        monkeypatch.setattr(limits, "admit_script", dead.register_script("return 1"))
        monkeypatch.setattr(limits, "settle_script", dead.register_script("return 1"))
        assert [(await ask()).status_code for _ in range(2)] == [200, 200]
