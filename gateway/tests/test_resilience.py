import asyncio
import json

import httpx
import pytest

from app.breaker import COOLDOWN_SECONDS, FAILURE_LIMIT, CircuitBreaker
from app.main import app
from app.providers import _error_code
from app.traces import Trace

from . import fake_provider
from .test_traces import redis, saved  # noqa: F401

BODY = {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}


@pytest.fixture
def ask(http, api_key):
    async def send(chaos: str | None = None, **extra) -> httpx.Response:
        # These tests repeat one request and need it to reach the providers each time.
        headers = {"Authorization": f"Bearer {api_key}", "X-Tomato-Cache": "skip"}
        if chaos:
            headers["X-Tomato-Chaos"] = f"fail-provider={chaos}"
        return await http.post("/v1/chat/completions", headers=headers, json={**BODY, **extra})

    return send


def called() -> list[str]:
    return [r["provider"] for r in fake_provider.seen]


async def test_one_blip_is_retried_on_the_same_provider(ask):
    fake_provider.fail_once["groq"] = (503, {})
    response = await ask()
    assert response.headers["x-tomato-provider"] == "groq"
    assert response.headers["x-tomato-attempts"] == "2"


async def test_short_retry_after_is_respected(ask):
    fake_provider.fail_once["groq"] = (429, {"retry-after": "0.05"})
    assert (await ask()).headers["x-tomato-provider"] == "groq"


async def test_long_retry_after_moves_on_at_once(ask):
    fake_provider.fail_once["groq"] = (429, {"retry-after": "30"})
    await ask()
    assert called() == ["groq", "gemini"]


async def test_bad_provider_key_is_not_retried(ask):
    fake_provider.modes["groq"] = "401"
    await ask()
    assert called() == ["groq", "gemini"]


async def test_timeout_moves_on_without_a_retry(ask, monkeypatch):
    monkeypatch.setattr("app.providers.TIMEOUT", httpx.Timeout(0.2))
    fake_provider.modes["groq"] = "slow"
    response = await ask()
    assert response.headers["x-tomato-provider"] == "gemini"
    assert called() == ["groq", "gemini"]


async def test_open_breaker_skips_the_provider_then_recovers(ask, redis):  # noqa: F811
    now = [0.0]
    breaker = app.state.router.breakers["groq"] = CircuitBreaker(clock=lambda: now[0])
    fake_provider.modes["groq"] = "500"
    for _ in range(FAILURE_LIMIT):
        assert (await ask()).status_code == 200
    calls = called()
    assert calls.count("groq") == FAILURE_LIMIT  # then it stopped being called

    trace = await saved(redis, (last := await ask()).headers["x-request-id"])
    assert called() == [*calls, "gemini"]
    skipped, answered = json.loads(trace["calls"])
    assert skipped["provider"] == "groq" and skipped["skipped"] and "breaker" in skipped["error"]
    assert answered["error"] is None
    assert trace["fell_back"] and last.headers["x-tomato-attempts"] == "1"

    fake_provider.modes["groq"] = "ok"
    now[0] = COOLDOWN_SECONDS + 1
    assert (await ask()).headers["x-tomato-provider"] == "groq"
    assert breaker.retry_at is None


async def test_chaos_does_not_open_the_real_breaker(ask):
    for _ in range(FAILURE_LIMIT + 1):
        assert (await ask(chaos="groq")).status_code == 200
    assert app.state.router.breakers["groq:chaos"].retry_at is not None
    assert (await ask()).headers["x-tomato-provider"] == "groq"


async def test_broken_stream_counts_as_a_failure(ask):
    fake_provider.modes["groq"] = "break-midway"
    assert "stream_interrupted" in (await ask(stream=True)).text
    assert app.state.router.breakers["groq"].failures == 1


async def test_bad_requests_do_not_count_against_the_provider(ask):
    fake_provider.modes["groq"] = "400"
    assert (await ask()).status_code == 400
    assert app.state.router.breakers["groq"].failures == 0


async def test_chaos_under_parallel_load(ask):
    responses = await asyncio.gather(*[ask(chaos="groq", stream=i % 2 == 0) for i in range(40)])
    assert {r.status_code for r in responses} == {200}
    assert "groq" not in called()


def test_breaker_allows_one_trial_at_a_time():
    now = [0.0]
    breaker = CircuitBreaker(clock=lambda: now[0])
    for _ in range(FAILURE_LIMIT - 1):
        breaker.failure()
    assert breaker.allow()
    breaker.failure()
    assert not breaker.allow()

    now[0] = COOLDOWN_SECONDS
    assert breaker.allow() and not breaker.allow()
    breaker.failure()  # the trial failed, so it stays open
    now[0] += COOLDOWN_SECONDS - 1
    assert not breaker.allow()

    now[0] += 1
    assert breaker.allow()
    breaker.success()
    assert breaker.allow() and breaker.allow()


def test_a_success_resets_the_count():
    breaker = CircuitBreaker()
    for _ in range(FAILURE_LIMIT * 2):
        breaker.failure()
        breaker.success()
    assert breaker.allow()


async def test_provider_error_code_is_kept_but_not_its_message():
    async def reason(body) -> str:
        return await _error_code(httpx.Response(402, json=body))

    message = "Your prompt 'my number is...' was refused"
    assert await reason({"error": {"code": "insufficient_quota", "message": message}}) == (
        " insufficient_quota"
    )
    gemini = [{"error": {"code": 402, "status": "RESOURCE_EXHAUSTED", "message": message}}]
    assert await reason(gemini) == " RESOURCE_EXHAUSTED"
    assert await reason({"error": message}) == ""
    assert await reason([]) == ""


@pytest.mark.parametrize("stream", [False, True])
async def test_empty_answer_moves_on_and_is_still_paid_for(ask, stream):
    fake_provider.modes["groq"] = "empty"
    for _ in range(FAILURE_LIMIT + 1):
        response = await ask(stream=stream)
        assert response.headers["x-tomato-provider"] == "gemini"
        assert "hi" in response.text and "from gemini" in response.text
    assert called()[-2:] == ["groq", "gemini"]  # the breaker stays closed, as groq is up
    trace = Trace(1, "auto", "cheapest", stream, calls=[])
    trace.calls = [{"model": "openai/gpt-oss-20b", "usage": fake_provider.USAGE}]
    trace.add_empty_answers(app.state.settings.models, 90)
    assert trace.prompt_tokens == 11 and trace.cost_inr > 0


async def test_model_defaults_give_way_to_the_caller(ask):
    await ask()
    await ask(reasoning_effort="high")
    sent = [body["reasoning_effort"] for body in fake_provider.seen]
    assert sent == ["low", "high"]
    await ask(model="gemini-3.5-flash-lite")
    assert "reasoning_effort" not in fake_provider.seen[-1]


async def test_tool_chat_can_move_between_providers(ask):
    def call(id_, **extra):
        return {
            "id": id_,
            "type": "function",
            "function": {"name": "f", "arguments": "{}"},
            **extra,
        }

    def chat(*calls):
        results = [{"role": "tool", "tool_call_id": c["id"], "content": "ok"} for c in calls]
        # A real answer from fal has these empty fields too.
        answer = {"role": "assistant", "content": None, "refusal": None, "reasoning": None}
        return [*BODY["messages"], {**answer, "tool_calls": [*calls]}, *results]

    async def sent_to(provider, *calls):
        fake_provider.seen.clear()
        await ask(chaos="groq" if provider == "gemini" else None, messages=chat(*calls))
        assert called() == [provider]
        answer = fake_provider.seen[0]["messages"][1]
        assert set(answer) == {"role", "content", "tool_calls"}
        return answer["tool_calls"]

    # Gemini refuses tool calls without its signature, so calls made elsewhere get a stand-in.
    first, second = await sent_to("gemini", call("1"), call("2"))
    assert "skip_thought_signature_validator" in str(first) and second == call("2")
    # A real signature is left alone, and other providers never see it.
    signed = call("1", extra_content={"google": {"thought_signature": "real"}})
    assert await sent_to("gemini", signed, call("2")) == [signed, call("2")]
    assert await sent_to("groq", signed) == [call("1")]


async def test_earlier_answers_keep_only_common_fields(ask):
    answer = {"role": "assistant", "content": "hi", "refusal": None, "reasoning": "x"}
    refused = {"role": "assistant", "content": None, "refusal": "I can't do that."}
    await ask(messages=[*BODY["messages"], answer, *BODY["messages"], refused, *BODY["messages"]])
    sent = fake_provider.seen[0]["messages"]
    assert sent[1] == {"role": "assistant", "content": "hi"}
    assert sent[3] == {"role": "assistant", "content": "I can't do that."}
