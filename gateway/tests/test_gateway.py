from dataclasses import replace

import httpx
import pytest
from openai import APIError, AsyncOpenAI, AuthenticationError

from app.config import load_settings
from app.main import app
from app.routing import parse_chaos, plan_route

from . import fake_provider
from .conftest import ROOT

HELLO = [{"role": "user", "content": "hello"}]
TOOLS = [{"type": "function", "function": {"name": "get_order", "parameters": {"type": "object"}}}]


@pytest.fixture
async def client(gateway_url, api_key):
    # The official SDK is the best check that we really are OpenAI-compatible.
    async with AsyncOpenAI(base_url=f"{gateway_url}/v1", api_key=api_key, max_retries=0) as c:
        yield c


async def read_text(stream) -> str:
    return "".join([c.choices[0].delta.content or "" async for c in stream if c.choices])


async def test_plain_reply(client):
    reply = await client.chat.completions.create(model="auto", messages=HELLO)
    assert reply.choices[0].message.content == "hi from groq"  # cheapest is the default policy
    assert reply.usage.total_tokens == 18


async def test_known_model_is_used(client):
    reply = await client.chat.completions.create(model="gpt-6-luna", messages=HELLO)
    assert reply.choices[0].message.content == "hi from openai"


async def test_stream_hides_usage_unless_asked(client):
    stream = await client.chat.completions.create(model="auto", messages=HELLO, stream=True)
    chunks = [c async for c in stream]
    assert "".join(c.choices[0].delta.content or "" for c in chunks) == "hi from groq"
    assert all(c.usage is None for c in chunks)
    assert fake_provider.seen[0]["stream_options"] == {"include_usage": True}


async def test_stream_returns_usage_when_asked(client):
    stream = await client.chat.completions.create(
        model="auto", messages=HELLO, stream=True, stream_options={"include_usage": True}
    )
    chunks = [c async for c in stream]
    assert chunks[-1].usage.total_tokens == 18


async def test_tool_calls(client):
    reply = await client.chat.completions.create(model="auto", messages=HELLO, tools=TOOLS)
    assert reply.choices[0].finish_reason == "tool_calls"
    assert reply.choices[0].message.tool_calls[0].function.name == "get_order"


async def test_streamed_tool_call_arguments_join_up(client):
    stream = await client.chat.completions.create(
        model="auto", messages=HELLO, tools=TOOLS, stream=True
    )
    arguments = ""
    async for chunk in stream:
        for call in chunk.choices[0].delta.tool_calls or []:
            arguments += call.function.arguments
    assert arguments == '{"order_id": "ORD-1"}'


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", ["gemini", "openai", "groq"])
async def test_chaos_header_never_fails_the_request(client, name, stream):
    reply = await client.chat.completions.create(
        model="auto",
        messages=HELLO,
        stream=stream,
        extra_headers={"X-Tomato-Chaos": f"fail-provider={name}"},
    )
    text = await read_text(reply) if stream else reply.choices[0].message.content
    assert text.startswith("hi from ") and name not in text
    assert name not in [r["provider"] for r in fake_provider.seen]


@pytest.mark.parametrize("mode", ["429", "500", "503", "401", "404"])
@pytest.mark.parametrize("stream", [False, True])
async def test_falls_back_on_provider_errors(client, mode, stream):
    fake_provider.modes["groq"] = mode
    reply = await client.chat.completions.create(model="auto", messages=HELLO, stream=stream)
    text = await read_text(reply) if stream else reply.choices[0].message.content
    assert text == "hi from gemini"


async def test_falls_back_when_provider_is_unreachable(client, monkeypatch):
    provider = app.state.router.providers["groq"]
    monkeypatch.setattr(provider, "config", replace(provider.config, base_url="http://127.0.0.1:1"))
    reply = await client.chat.completions.create(model="auto", messages=HELLO)
    assert reply.choices[0].message.content == "hi from gemini"


async def test_empty_stream_falls_back(client):
    fake_provider.modes["groq"] = "empty-stream"
    stream = await client.chat.completions.create(model="auto", messages=HELLO, stream=True)
    assert await read_text(stream) == "hi from gemini"


async def test_broken_stream_reports_an_error_and_does_not_switch(client):
    fake_provider.modes["groq"] = "break-midway"
    stream = await client.chat.completions.create(model="auto", messages=HELLO, stream=True)
    with pytest.raises(APIError):
        await read_text(stream)
    assert [r["provider"] for r in fake_provider.seen] == ["groq"]


async def test_bad_request_is_not_retried_elsewhere(http, api_key):
    fake_provider.modes["groq"] = "400"
    response = await http.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "auto", "messages": HELLO},
    )
    assert response.status_code == 400
    assert len(fake_provider.seen) == 1


async def test_all_providers_down(http, api_key):
    fake_provider.modes.update(gemini="500", openai="500", groq="500")
    response = await http.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"messages": HELLO, "stream": True},
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "all_providers_failed"


async def test_wrong_key_is_rejected(gateway_url):
    async with AsyncOpenAI(base_url=f"{gateway_url}/v1", api_key="nope", max_retries=0) as c:
        with pytest.raises(AuthenticationError):
            await c.chat.completions.create(model="auto", messages=HELLO)


@pytest.mark.parametrize("body", [b"{", b"[]", b"{}", b'{"messages": []}', b'{"messages": ["x"]}'])
async def test_malformed_chat_request(http, api_key, body):
    response = await http.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"}, content=body
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


async def test_eval_providers(http):
    assert (await http.get("/api/eval/providers")).json() == {
        "providers": ["gemini", "openai", "groq"]
    }


async def test_eval_team_stores_its_limits_and_only_a_key_hash(http):
    limits = {"rpm": 5, "budget_inr": 2.5, "blocked_topics": ["politics"]}
    response = await http.post("/api/eval/team", json=limits)
    assert list(response.json()) == ["api_key"]
    api_key = response.json()["api_key"]
    team = await app.state.teams.authenticate(f"Bearer {api_key}")
    assert (team.rpm, team.budget_inr, team.blocked_topics) == (5, 2.5, ("politics",))
    stored = await app.state.teams.pool.fetch("SELECT key_hash, key_prefix FROM api_keys")
    assert api_key not in str(stored)


@pytest.mark.parametrize(
    "body", [{"rpm": 0}, {"rpm": "5"}, {"budget_inr": -1}, {"blocked_topics": "politics"}, []]
)
async def test_eval_team_rejects_bad_input(http, body):
    assert (await http.post("/api/eval/team", json=body)).status_code == 400


async def test_eval_hooks_can_be_switched_off(http):
    original = app.state.settings
    app.state.settings = replace(original, eval_hooks_enabled=False)
    try:
        assert (await http.get("/api/eval/providers")).status_code == 404
        assert (await http.post("/api/eval/team")).status_code == 404
    finally:
        app.state.settings = original


async def test_token_limit_uses_each_providers_field_name(client):
    for model in ("gpt-6-luna", "gemini-3.5-flash-lite"):
        await client.chat.completions.create(model=model, messages=HELLO, max_tokens=50)
    openai_body, gemini_body = fake_provider.seen
    assert openai_body["max_completion_tokens"] == 50 and "max_tokens" not in openai_body
    assert gemini_body["max_tokens"] == 50


async def test_policies_order_models(gateway_url):
    def first(policy):
        return plan_route(app.state.settings.models, "auto", policy)[0].provider

    assert (first("cheapest"), first("fastest"), first("best_quality")) == (
        "groq",
        "groq",
        "openai",
    )


def test_parse_chaos():
    assert parse_chaos("fail-provider=Gemini") == {"gemini"}
    assert parse_chaos("something-else=x") == set()
    assert parse_chaos(None) == set()


async def test_health(http: httpx.AsyncClient):
    assert (await http.get("/healthz")).json()["status"] == "ok"


def test_the_real_model_catalogue_loads(gateway_url, monkeypatch):
    monkeypatch.setenv("MODELS_CONFIG", str(ROOT / "config/models.json"))
    settings = load_settings()
    assert {m.provider for m in settings.models} == {"gemini", "openai", "groq"}
    assert all(m.input_usd_per_million > 0 for m in settings.models)
