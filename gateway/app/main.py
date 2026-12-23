"""The gateway's HTTP API."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from redis.asyncio import Redis

from .config import Model, load_settings
from .errors import GatewayError, bad_request
from .eval_hooks import router as eval_router
from .providers import Provider, ProviderError
from .routing import Router, parse_chaos
from .teams import TeamStore
from .traces import Trace, TraceQueue

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    if len(settings.providers) < 2:
        log.warning("fewer than 2 providers have keys, so fallback cannot work")
    async with (
        asyncpg.create_pool(settings.database_url, min_size=2, max_size=10) as pool,
        httpx.AsyncClient(limits=httpx.Limits(max_connections=200)) as client,
        # Short timeouts: a stuck Redis must not hold anything up for long.
        Redis.from_url(settings.redis_url, socket_timeout=1, socket_connect_timeout=1) as redis,
    ):
        providers = {name: Provider(cfg, client) for name, cfg in settings.providers.items()}
        app.state.settings = settings
        app.state.teams = TeamStore(pool)
        app.state.router = Router(providers, settings.models)
        app.state.traces = TraceQueue(redis)
        sender = asyncio.create_task(app.state.traces.run())
        yield
        try:  # give the last traces a moment to leave
            await asyncio.wait_for(app.state.traces.queue.join(), timeout=5)
        except TimeoutError:
            log.warning("shut down with traces still queued")
        sender.cancel()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
app.include_router(eval_router)


@app.exception_handler(GatewayError)
async def gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
    return JSONResponse(exc.body, status_code=exc.status, headers=exc.headers)


@app.get("/healthz")
async def healthz(request: Request) -> dict:
    await request.app.state.teams.pool.fetchval("SELECT 1")
    return {"status": "ok", "traces_dropped": request.app.state.traces.dropped}


async def read_chat_request(request: Request) -> dict:
    """Check only what the gateway relies on. Everything else passes through to the provider."""
    try:
        body = json.loads(await request.body())
    except ValueError:
        raise bad_request("The body must be valid JSON.") from None
    if not isinstance(body, dict):
        raise bad_request("The body must be a JSON object.")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise bad_request("'messages' must be a non-empty list.")
    if not all(isinstance(m, dict) and isinstance(m.get("role"), str) for m in messages):
        raise bad_request("Each message must be an object with a 'role'.")
    if not isinstance(body.get("stream", False), (bool, type(None))):
        raise bad_request("'stream' must be true or false.")
    body["model"] = str(body.get("model") or "auto")
    return body


def trace_headers(trace: Trace) -> dict[str, str]:
    return {
        "X-Request-Id": trace.id,
        "X-Tomato-Provider": trace.provider,
        "X-Tomato-Model": trace.model,
        "X-Tomato-Attempts": str(len(trace.calls)),
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state = request.app.state
    team = await state.teams.authenticate(request.headers.get("authorization"))
    body = await read_chat_request(request)
    failing = parse_chaos(request.headers.get("x-tomato-chaos"))
    policy = team.routing_policy
    streamed = bool(body.get("stream"))
    trace = Trace(team.id, body["model"], policy, streamed)

    handed_over = False
    try:
        if streamed:
            first, rest, model = await state.router.stream(body, policy, failing, trace.calls)
            trace.first_token_ms = trace.elapsed_ms()
            trace.served_by(model)
            events = to_sse(first, rest, body, model, trace, state)
            handed_over = True  # to_sse finishes the trace when the stream ends
            headers = {**trace_headers(trace), "Cache-Control": "no-cache"}
            return StreamingResponse(events, media_type="text/event-stream", headers=headers)

        reply, model = await state.router.complete(body, policy, failing, trace.calls)
        trace.served_by(model)
        trace.add_usage(reply.get("usage"), model, state.settings.inr_per_usd)
        trace.status = "ok"
        return JSONResponse(reply, headers=trace_headers(trace))
    except GatewayError as exc:
        trace.status = "error"
        trace.error_code = exc.body["error"]["code"]
        exc.headers["X-Request-Id"] = trace.id
        raise
    finally:
        if not handed_over:
            state.traces.finish(trace)


async def to_sse(
    first: dict, rest: AsyncIterator[dict], body: dict, model: Model, trace: Trace, state
) -> AsyncIterator[str]:
    wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    usage = first.get("usage")
    try:
        yield sse_event(first, wants_usage)
        async for chunk in rest:
            usage = chunk.get("usage") or usage  # the last one seen is the final count
            yield sse_event(chunk, wants_usage)
        trace.status = "ok"
        yield "data: [DONE]\n\n"
    except ProviderError as exc:
        # The client already has part of the reply, so switching provider would garble it.
        log.warning("stream broke part way: %s", exc)
        trace.status = "interrupted"
        trace.error_code = "stream_interrupted"
        error = {"message": "The provider's stream broke.", "type": "upstream_error"}
        yield f"data: {json.dumps({'error': {**error, 'code': 'stream_interrupted'}})}\n\n"
    finally:
        trace.add_usage(usage, model, state.settings.inr_per_usd)
        state.traces.finish(trace)
        await rest.aclose()  # also stops the provider call if the client disconnects


def sse_event(chunk: dict, wants_usage: bool) -> str:
    """We always request usage upstream, so hide it from clients that did not ask for it."""
    if not wants_usage and "usage" in chunk:
        if not chunk.get("choices"):
            return ""
        chunk = {k: v for k, v in chunk.items() if k != "usage"}
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
