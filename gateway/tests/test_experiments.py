import asyncio

import pytest

from app.experiments import Experiment
from app.main import app

from . import fake_provider
from .test_prompts import ADMIN, AdminTeam, team  # noqa: F401
from .test_traces import redis, saved  # noqa: F401

GROQ, GEMINI, OPENAI = "openai/gpt-oss-20b", "gemini-3.5-flash-lite", "gpt-6-luna"
HELLO = [{"role": "user", "content": "hello"}]
AB = {"kind": "ab", "model_a": GROQ, "model_b": GEMINI, "percent": 50}
SHADOW = {"kind": "shadow", "model_b": GEMINI, "percent": 100}


async def results(team: AdminTeam, redis, last_id: str) -> dict:  # noqa: F811
    await app.state.experiments.drain()
    await saved(redis, last_id)
    experiment = (await team.admin("experiments")).json()["experiments"][0]
    return {r["variant"]: r for r in experiment["results"]}


def test_people_stay_in_their_group_and_the_split_is_right():
    experiment = Experiment(7, "ab", GROQ, GEMINI, 20)
    picks = [experiment.picks_b(f"user-{i}") for i in range(5000)]
    assert picks == [experiment.picks_b(f"user-{i}") for i in range(5000)]
    assert 0.17 < sum(picks) / 5000 < 0.23


async def test_ab_splits_traffic_and_measures_both(team, redis):  # noqa: F811
    assert (await team.admin("experiments", AB)).status_code == 200
    served = {}
    for i in range(20):
        for _ in range(2):
            response = await team.ask(messages=HELLO, user=f"u{i}")
            served.setdefault(f"u{i}", set()).add(response.headers["x-tomato-provider"])
        rating = {"request_id": response.headers["x-request-id"], "good": i % 2 == 0}
        key = {"Authorization": f"Bearer {team.key}"}
        assert (await team.http.post("/v1/feedback", headers=key, json=rating)).status_code == 200
    assert all(len(providers) == 1 for providers in served.values())
    assert set.union(*served.values()) == {"groq", "gemini"}

    found = await results(team, redis, response.headers["x-request-id"])
    assert found["a"]["requests"] + found["b"]["requests"] == 40
    assert found["a"]["ratings"] + found["b"]["ratings"] == 20
    assert found["a"]["good"] + found["b"]["good"] == 10
    assert all(r["p50_ms"] > 0 and r["cost_inr"] > 0 and r["failed"] == 0 for r in found.values())


async def test_ab_still_falls_back_and_respects_a_named_model(team, redis):  # noqa: F811
    await team.admin("experiments", {**AB, "percent": 100})
    fake_provider.modes["gemini"] = "500"
    response = await team.ask(messages=HELLO)
    assert response.headers["x-tomato-provider"] == "groq"
    named = await team.ask(messages=HELLO, model=OPENAI)
    assert named.headers["x-tomato-provider"] == "openai"
    found = await results(team, redis, named.headers["x-request-id"])
    assert list(found) == ["b"] and (found["b"]["requests"], found["b"]["fell_back"]) == (1, 1)


@pytest.mark.parametrize("stream", [False, True])
async def test_shadow_copies_are_measured_and_never_seen(team, redis, stream):  # noqa: F811
    await team.admin("experiments", SHADOW)
    response = await team.ask(messages=HELLO, stream=stream)
    assert "from gemini" not in response.text and "from groq" in response.text
    found = await results(team, redis, response.headers["x-request-id"])
    assert (found["a"]["requests"], found["b"]["requests"]) == (1, 1)
    assert 0 < found["b"]["similarity"] <= 1 and found["a"]["similarity"] is None
    copy = fake_provider.seen[-1]
    assert copy["provider"] == "gemini" and copy["messages"] == HELLO and not copy["stream"]


async def test_long_answers_are_compared_by_their_start(team, redis):  # noqa: F811
    await team.admin("experiments", SHADOW)
    long = "- **पनीर टिक्का**: मसालेदार और स्वादिष्ट\n" * 200
    fake_provider.answers.update({("groq", "hello"): long, ("gemini", "hello"): long})
    response = await team.ask(messages=HELLO)
    found = await results(team, redis, response.headers["x-request-id"])
    assert found["b"]["similarity"] == pytest.approx(1, abs=0.01) and found["b"]["compared"] == 1


async def test_a_failing_shadow_does_not_touch_real_traffic(team, redis):  # noqa: F811
    await team.admin("experiments", SHADOW)
    fake_provider.modes["gemini"] = "500"
    for _ in range(8):
        response = await team.ask(messages=HELLO)
        assert response.status_code == 200
        await app.state.experiments.drain()
    found = await results(team, redis, response.headers["x-request-id"])
    assert found["b"]["failed"] == 8 and found["a"]["failed"] == 0
    fake_provider.modes.clear()
    named = await team.ask(messages=HELLO, model=GEMINI)
    assert named.headers["x-tomato-provider"] == "gemini"  # its breaker for real calls is closed


async def test_shadow_does_not_slow_the_answer(team):  # noqa: F811
    await team.admin("experiments", SHADOW)
    fake_provider.modes["gemini"] = "slow"
    async with asyncio.timeout(0.8):
        await team.ask(messages=HELLO)
    await app.state.experiments.drain()


async def test_stop_and_mistakes(team, http):  # noqa: F811
    started = (await team.admin("experiments", AB)).json()["id"]
    assert (await team.admin("experiments", SHADOW)).status_code == 409
    assert (await team.admin(f"experiments/{started}/stop", {})).status_code == 200
    assert (await team.admin(f"experiments/{started}/stop", {})).status_code == 404
    await team.ask(messages=HELLO)
    assert fake_provider.seen[-1]["model"] == GROQ  # back to the normal routing
    for change in ({"kind": "x"}, {"percent": 0}, {"model_b": "nope"}, {"model_b": GROQ}):
        assert (await team.admin("experiments", {**AB, **change})).status_code == 400
    assert (
        await http.post("/api/admin/teams/0/experiments", headers=ADMIN, json=AB)
    ).status_code == 404
    key = {"Authorization": f"Bearer {team.key}"}
    for body in ({"good": True}, {"request_id": "x", "good": True}, {"request_id": 5}):
        assert (await http.post("/v1/feedback", headers=key, json=body)).status_code == 400
    assert (await http.post("/v1/feedback", json={})).status_code == 401
