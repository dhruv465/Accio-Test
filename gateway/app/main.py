"""The gateway's HTTP API."""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import load_settings
from .errors import GatewayError, bad_request
from .eval_hooks import router as eval_router
from .providers import Provider, ProviderError
from .routing import Routed, Router, parse_chaos
from .teams import TeamStore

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
    ):
        providers = {name: Provider(cfg, client) for name, cfg in settings.providers.items()}
        app.state.settings = settings
        app.state.teams = TeamStore(pool)
        app.state.router = Router(providers, settings.models)
        yield


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
app.include_router(eval_router)


@app.exception_handler(GatewayError)
async def gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
    return JSONResponse(exc.body, status_code=exc.status)


@app.get("/healthz")
async def healthz(request: Request) -> dict:
    await request.app.state.teams.pool.fetchval("SELECT 1")
    return {"status": "ok"}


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


def routing_headers(routed: Routed) -> dict[str, str]:
    return {
        "X-Tomato-Provider": routed.model.provider,
        "X-Tomato-Model": routed.model.name,
        "X-Tomato-Attempts": str(routed.attempts),
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state = request.app.state
    team = await state.teams.authenticate(request.headers.get("authorization"))
    body = await read_chat_request(request)
    failing = parse_chaos(request.headers.get("x-tomato-chaos"))

    if not body.get("stream"):
        reply, routed = await state.router.complete(body, team.routing_policy, failing)
        return JSONResponse(reply, headers=routing_headers(routed))

    wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    first, rest, routed = await state.router.stream(body, team.routing_policy, failing)
    return StreamingResponse(
        to_sse(first, rest, wants_usage),
        media_type="text/event-stream",
        headers={**routing_headers(routed), "Cache-Control": "no-cache"},
    )


async def to_sse(first: dict, rest: AsyncIterator[dict], wants_usage: bool) -> AsyncIterator[str]:
    try:
        yield sse_event(first, wants_usage)
        async for chunk in rest:
            yield sse_event(chunk, wants_usage)
        yield "data: [DONE]\n\n"
    except ProviderError as exc:
        # The client already has part of the reply, so switching provider would garble it.
        log.warning("stream broke part way: %s", exc)
        error = {"message": "The provider's stream broke.", "type": "upstream_error"}
        yield f"data: {json.dumps({'error': {**error, 'code': 'stream_interrupted'}})}\n\n"
    finally:
        await rest.aclose()  # also stops the provider call if the client disconnects


def sse_event(chunk: dict, wants_usage: bool) -> str:
    """We always request usage upstream, so hide it from clients that did not ask for it."""
    if not wants_usage and "usage" in chunk:
        if not chunk.get("choices"):
            return ""
        chunk = {k: v for k, v in chunk.items() if k != "usage"}
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
