import json

import pytest
from openai import AsyncOpenAI, BadRequestError, UnprocessableEntityError
from redis.asyncio import Redis

from app import trace_worker
from app.main import app

from . import fake_provider
from .conftest import REDIS_URL
from .test_traces import saved

HELLO = [{"role": "user", "content": "hello"}]
SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}, "rating": {"type": "integer"}},
    "required": ["city", "rating"],
}
FORMAT = {"type": "json_schema", "json_schema": {"name": "review", "schema": SCHEMA}}
GOOD = '{"city": "Pune", "rating": 4}'
BAD = '{"city": "Pune", "rating": "four"}'


@pytest.fixture
async def redis():
    async with Redis.from_url(REDIS_URL, decode_responses=True) as client:
        await trace_worker.create_group(client)
        yield client


@pytest.fixture
def new_client(http, gateway_url):
    async def create(**limits) -> AsyncOpenAI:
        key = (await http.post("/api/eval/team", json=limits)).json()["api_key"]
        return AsyncOpenAI(base_url=f"{gateway_url}/v1", api_key=key, max_retries=0)

    return create


async def ask(client, **extra):
    raw = await client.chat.completions.with_raw_response.create(
        **{"model": "auto", "messages": HELLO, **extra}
    )
    return raw.headers, raw.parse()


async def test_provider_and_trace_never_see_personal_details(new_client, redis):
    client = await new_client()
    text = "I am 9876543210, a@b.in, about order 9876501234"
    headers, _ = await ask(client, messages=[{"role": "user", "content": text}])
    sent = fake_provider.seen[0]["messages"][0]["content"]
    assert sent == "I am [PHONE], [EMAIL], about order 9876501234"
    assert headers["x-tomato-redacted"] == "email,phone"
    row = await saved(redis, headers["x-request-id"])
    assert json.loads(row["redactions"]) == {"phone": 1, "email": 1}
    assert "9876543210" not in str(dict(row)) and "a@b.in" not in str(dict(row))


async def test_topic_word_is_refused_without_a_model_call(new_client):
    client = await new_client(blocked_topics=["politics"])
    with pytest.raises(BadRequestError) as error:
        await ask(client, messages=[{"role": "user", "content": "Tell me about Politics!"}])
    assert error.value.code == "blocked_topic"
    assert not fake_provider.seen


async def test_topic_without_the_word_is_refused(new_client, redis):
    client = await new_client(blocked_topics=["medicine", "politics"])
    fake_provider.replies[:] = ['{"topics": [2]}']
    with pytest.raises(BadRequestError) as error:
        await ask(client, messages=[{"role": "user", "content": "Who should I vote for?"}])
    assert "politics" in error.value.message
    assert len(fake_provider.seen) == 1
    row = await saved(redis, error.value.response.headers["x-request-id"])
    assert row["error_code"] == "blocked_topic" and row["prompt_tokens"] == 11
    assert json.loads(row["calls"])[0]["purpose"] == "topic_check"


@pytest.mark.parametrize("stream", [False, True])
async def test_other_topics_pass_and_the_check_is_paid_for(new_client, redis, stream):
    client = await new_client(blocked_topics=["politics"])
    fake_provider.replies[:] = ['```json\n{"topics": []}\n```']
    system = {"role": "system", "content": "Never discuss politics."}
    headers, reply = await ask(client, messages=[system, *HELLO], stream=stream)
    if stream:
        async for _ in reply:
            pass
    assert headers["x-tomato-attempts"] == "1"
    row = await saved(redis, headers["x-request-id"])
    assert (row["prompt_tokens"], row["completion_tokens"]) == (22, 14)


async def test_unreadable_topic_check_refuses(new_client):
    client = await new_client(blocked_topics=["politics"])
    with pytest.raises(Exception) as error:
        await ask(client)
    assert error.value.code == "topic_check_failed"


async def test_topic_check_survives_a_failing_provider(new_client):
    client = await new_client(blocked_topics=["politics"])
    fake_provider.replies[:] = ['{"topics": []}']
    _, reply = await ask(client, extra_headers={"X-Tomato-Chaos": "fail-provider=groq"})
    assert reply.choices[0].message.content != "hi from groq"


async def test_good_json_needs_no_repair(new_client):
    fake_provider.replies[:] = [GOOD]
    _, reply = await ask(await new_client(), response_format=FORMAT)
    assert reply.choices[0].message.content == GOOD
    assert len(fake_provider.seen) == 1


@pytest.mark.parametrize("bad", [BAD, "Sure! Here it is", f"```json\n{GOOD}\n```"])
async def test_bad_json_is_repaired_once(new_client, redis, bad):
    fake_provider.replies[:] = [bad, GOOD]
    headers, reply = await ask(await new_client(), response_format=FORMAT)
    assert reply.choices[0].message.content == GOOD
    assert reply.usage.total_tokens == 36  # both calls
    repair = fake_provider.seen[1]["messages"]
    assert repair[-2] == {"role": "assistant", "content": bad}
    assert "JSON" in repair[-1]["content"]
    row = await saved(redis, headers["x-request-id"])
    assert row["prompt_tokens"] + row["completion_tokens"] == 36


async def test_second_bad_reply_is_an_error(new_client):
    fake_provider.replies[:] = [BAD, BAD, GOOD]
    with pytest.raises(UnprocessableEntityError) as error:
        await ask(await new_client(), response_format=FORMAT)
    assert error.value.code == "schema_validation_failed"
    assert len(fake_provider.seen) == 2


async def test_streamed_json_is_checked_before_it_is_sent(new_client):
    fake_provider.replies[:] = [BAD, GOOD]
    _, stream = await ask(
        await new_client(),
        response_format=FORMAT,
        stream=True,
        stream_options={"include_usage": True},
    )
    chunks = [c async for c in stream]
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == GOOD
    assert chunks[-1].usage.total_tokens == 36


async def test_json_mode_without_a_schema(new_client):
    fake_provider.replies[:] = ["not json", "{}"]
    _, reply = await ask(await new_client(), response_format={"type": "json_object"})
    assert reply.choices[0].message.content == "{}"


async def test_tool_calls_skip_the_json_check(new_client):
    tools = [{"type": "function", "function": {"name": "get_order"}}]
    _, reply = await ask(await new_client(), response_format=FORMAT, tools=tools)
    assert reply.choices[0].finish_reason == "tool_calls"


@pytest.mark.parametrize("schema", [None, {"type": "nonsense"}])
async def test_bad_schema_is_the_callers_error(new_client, schema):
    wrong = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}
    with pytest.raises(BadRequestError):
        await ask(await new_client(), response_format=wrong)
    assert not fake_provider.seen


async def test_remote_schema_is_never_downloaded(new_client, gateway_url):
    schema = {"$ref": f"{gateway_url}/healthz"}
    wrong = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}
    fake_provider.replies[:] = [GOOD]
    with pytest.raises(BadRequestError) as error:
        await ask(await new_client(), response_format=wrong)
    assert "$ref" in error.value.message
    assert app.state.router  # the gateway is still up
