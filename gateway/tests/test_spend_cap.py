import asyncio

import pytest

from app.main import app
from app.spend_cap import SpendCap

from . import fake_provider
from .test_resilience import ask, called  # noqa: F401

# What the fake provider's 11 + 7 tokens cost on groq, in micro-dollars, rounded up.
REAL_MICRO = 3


@pytest.fixture
async def cap(gateway_url, monkeypatch):
    """Puts a cap on groq, the provider that answers first in these tests."""
    pool = app.state.teams.pool
    await pool.execute("DELETE FROM provider_spend")
    cap = SpendCap(pool, "groq", 1.0)
    monkeypatch.setattr(app.state.router.providers["groq"], "cap", cap)
    monkeypatch.setitem(app.state.caps, "groq", cap)
    yield cap
    await cap.drain()


async def spent(cap) -> int:
    await cap.drain()
    return await cap.pool.fetchval("SELECT micro_usd FROM provider_spend") or 0


@pytest.mark.parametrize("stream", [False, True])
async def test_real_cost_replaces_the_hold(ask, cap, stream):  # noqa: F811
    assert (await ask(stream=stream)).status_code == 200
    assert called() == ["groq"]
    assert await spent(cap) == REAL_MICRO


async def test_cost_reported_by_the_provider_wins(ask, cap, monkeypatch):  # noqa: F811
    monkeypatch.setitem(fake_provider.USAGE, "cost", 0.002)
    await ask()
    assert await spent(cap) == 2000


async def test_nothing_is_sent_once_the_cap_is_reached(ask, cap):  # noqa: F811
    cap.cap = 1
    for _ in range(6):  # more than the breaker allows, because the provider is not at fault
        assert (await ask()).headers["x-tomato-provider"] == "gemini"
    assert set(called()) == {"gemini"}
    assert await spent(cap) == 0
    cap.cap = 1_000_000
    assert (await ask()).headers["x-tomato-provider"] == "groq"


async def test_parallel_calls_cannot_pass_the_cap(ask, cap):  # noqa: F811
    fake_provider.modes["groq"] = "slow"
    cap.cap = 3500  # each call holds about 1,250
    replies = await asyncio.gather(*[ask() for _ in range(10)])
    assert [r.status_code for r in replies] == [200] * 10
    assert called().count("groq") == 2
    assert await spent(cap) == 2 * REAL_MICRO


async def test_failed_calls_are_free_and_unknown_costs_stay(ask, cap):  # noqa: F811
    fake_provider.modes["groq"] = "500"
    await ask()
    assert await spent(cap) == 0
    fake_provider.modes["groq"] = "break-midway"  # we never learn what this one cost
    await ask(stream=True)
    assert await spent(cap) > 1000


async def test_no_answer_from_the_database_means_no_call(ask, cap, monkeypatch):  # noqa: F811
    class Down:
        async def fetchrow(self, *_):
            raise TimeoutError

    monkeypatch.setattr(cap, "pool", Down())
    assert (await ask()).headers["x-tomato-provider"] == "gemini"
    monkeypatch.undo()


async def test_extras_that_cost_more_are_not_sent(ask, cap):  # noqa: F811
    await ask(models=["dear/model"], plugins=[{"id": "web"}], temperature=0.5)
    sent = fake_provider.seen[0]
    assert sent["temperature"] == 0.5 and sent["max_completion_tokens"] == 4096
    assert "models" not in sent and "plugins" not in sent
    fake_provider.seen.clear()
    await ask(tools=[{"type": "openrouter:web_search"}])
    assert called() == ["gemini"]


async def test_dashboard_shows_the_cap(http, cap):
    headers = {"Authorization": "Bearer viewer-test"}
    data = (await http.get("/api/admin/metrics", headers=headers)).json()
    assert data["caps"] == [{"provider": "groq", "spent_usd": 0, "cap_usd": 1.0}]
