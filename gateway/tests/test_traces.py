import asyncio
import json

import asyncpg
import pytest
from redis.asyncio import Redis

from app import trace_worker
from app.main import app
from app.traces import QUEUE_SIZE, Trace, TraceQueue

from . import fake_provider
from .conftest import REDIS_URL

SECRET = "my number is 9876543210"
BODY = {"model": "auto", "messages": [{"role": "user", "content": SECRET}]}


@pytest.fixture
async def redis():
    async with Redis.from_url(REDIS_URL, decode_responses=True) as client:
        await trace_worker.create_group(client)
        yield client


@pytest.fixture
def ask(http, api_key):
    async def send(headers=None, **extra):
        headers = {"Authorization": f"Bearer {api_key}", **(headers or {})}
        return await http.post("/v1/chat/completions", headers=headers, json={**BODY, **extra})

    return send


async def saved(redis, request_id: str) -> asyncpg.Record:
    await app.state.traces.queue.join()
    pool = app.state.teams.pool
    while await trace_worker.process_batch(redis, pool, ">", block_ms=1):
        pass
    return await pool.fetchrow("SELECT * FROM traces WHERE id = $1", request_id)


@pytest.mark.parametrize("stream", [False, True])
async def test_trace_of_a_good_request(ask, redis, stream):
    response = await ask(stream=stream)
    steps = [s.split(";")[0] for s in response.headers["server-timing"].split(", ")]
    assert steps == ["limits", "topics", "provider"]  # the cache is skipped here
    trace = await saved(redis, response.headers["x-request-id"])
    assert (trace["status"], trace["provider"], trace["fell_back"]) == ("ok", "groq", False)
    assert (trace["prompt_tokens"], trace["completion_tokens"]) == (11, 7)
    usd = (11 * 0.075 + 7 * 0.30) / 1_000_000
    assert float(trace["cost_inr"]) == pytest.approx(usd * app.state.settings.inr_per_usd, abs=1e-8)
    assert trace["latency_ms"] > 0
    assert (trace["first_token_ms"] is not None) == stream
    assert SECRET not in str(dict(trace))


async def test_trace_shows_the_fallback(ask, redis):
    response = await ask(headers={"X-Tomato-Chaos": "fail-provider=groq"})
    trace = await saved(redis, response.headers["x-request-id"])
    assert trace["fell_back"] and trace["provider"] == "gemini"
    calls = json.loads(trace["calls"])
    assert [(c["provider"], c["error"]) for c in calls] == [
        ("groq", "groq: chaos header"),
        ("groq", "groq: chaos header"),
        ("gemini", None),
    ]


async def test_failed_request_is_traced(ask, redis):
    fake_provider.modes.update(gemini="500", openai="500", groq="500")
    response = await ask()
    trace = await saved(redis, response.headers["x-request-id"])
    assert (trace["status"], trace["error_code"]) == ("error", "all_providers_failed")
    assert trace["provider"] is None and trace["cost_inr"] is None


async def test_broken_stream_is_traced(ask, redis):
    fake_provider.modes["groq"] = "break-midway"
    response = await ask(stream=True)
    trace = await saved(redis, response.headers["x-request-id"])
    assert trace["status"] == "interrupted"


async def test_client_leaving_is_traced(http, api_key, redis):
    fake_provider.modes["groq"] = "slow-stream"
    headers = {"Authorization": f"Bearer {api_key}"}
    body = {**BODY, "stream": True}
    async with http.stream("POST", "/v1/chat/completions", headers=headers, json=body) as response:
        request_id = response.headers["x-request-id"]
        await anext(response.aiter_lines())
    for _ in range(40):
        await asyncio.sleep(0.05)
        if trace := await saved(redis, request_id):
            break
    assert trace["status"] == "client_left"
    assert trace["usage_estimated"] and trace["cost_inr"] > 0


async def test_worker_restart_neither_loses_nor_repeats_a_trace(ask, redis, monkeypatch):
    pool = app.state.teams.pool
    request_id = (await ask()).headers["x-request-id"]
    await app.state.traces.queue.join()

    # Crash after saving but before acknowledging.
    async def crash(*_):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(redis, "xack", crash)
        with pytest.raises(ConnectionError):
            await trace_worker.process_batch(redis, pool, ">", block_ms=1)

    assert await trace_worker.process_batch(redis, pool, "0", block_ms=1) >= 1
    assert await trace_worker.process_batch(redis, pool, "0", block_ms=1) == 0
    count = await pool.fetchval("SELECT count(*) FROM traces WHERE id = $1", request_id)
    assert count == 1


async def test_requests_still_work_when_redis_is_down(ask, monkeypatch):
    async with Redis.from_url("redis://127.0.0.1:1") as dead:
        monkeypatch.setattr(app.state.traces, "redis", dead)
        before = app.state.traces.dropped
        assert (await ask()).status_code == 200
        await app.state.traces.queue.join()
        assert app.state.traces.dropped == before + 1


async def test_full_queue_drops_instead_of_waiting():
    queue = TraceQueue(redis=None)
    for _ in range(QUEUE_SIZE + 3):
        queue.finish(Trace(1, "auto", "cheapest", False))
    assert queue.dropped == 3


async def test_a_quiet_stream_is_not_an_error(redis):
    async with trace_worker.connect(REDIS_URL) as client:
        await trace_worker.create_group(client)
        wait = trace_worker.WAIT_SECONDS * 1000
        assert await trace_worker.process_batch(client, None, ">", block_ms=wait) == 0
