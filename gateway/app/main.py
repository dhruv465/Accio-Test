"""The gateway's HTTP API."""

import asyncio
import gc
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import httpx
import orjson
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from httpx_aiohttp import AiohttpTransport
from redis.asyncio import Redis
from starlette.routing import Route

from . import json_output, topics
from .admin import router as admin_router
from .cache import Lookup, SemanticCache, as_reply
from .config import Model, load_settings
from .embeddings import Embedder
from .errors import GatewayError, bad_request
from .eval_hooks import router as eval_router
from .evals import EvalRunner
from .experiments import Experiments, answer_text
from .experiments import admin as experiments_router
from .experiments import public as feedback_router
from .limits import Hold, Limits, estimate_prompt_tokens
from .mcp_server import McpEndpoint
from .mcp_server import start as start_mcp
from .metrics import router as metrics_router
from .pii import redact_request
from .prompts import PromptStore
from .providers import Provider, ProviderError
from .routing import Router, parse_chaos
from .spend_cap import SpendCap
from .teams import Team, TeamStore
from .traces import Trace, TraceQueue

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("gateway")

POOL = httpx.Limits(max_connections=200)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    if len(settings.providers) < 2:
        log.warning("fewer than 2 providers have keys, so fallback cannot work")
    async with (
        asyncpg.create_pool(settings.database_url, min_size=2, max_size=10) as pool,
        # aiohttp reads streams with about half the processor time of httpx on its own.
        httpx.AsyncClient(transport=AiohttpTransport(limits=POOL)) as client,
        # Short timeouts: a stuck Redis must not hold anything up for long.
        Redis.from_url(settings.redis_url, socket_timeout=1, socket_connect_timeout=1) as redis,
    ):
        app.state.caps = {
            name: SpendCap(pool, name, cfg.spend_cap_usd)
            for name, cfg in settings.providers.items()
            if cfg.spend_cap_usd is not None
        }
        providers = {
            name: Provider(cfg, client, app.state.caps.get(name))
            for name, cfg in settings.providers.items()
        }
        app.state.settings = settings
        app.state.redis = redis
        app.state.teams = TeamStore(pool)
        app.state.router = Router(providers, settings.models)
        app.state.traces = TraceQueue(redis)
        app.state.limits = Limits(
            redis, settings.models, settings.inr_per_usd, settings.eval_daily_inr
        )
        app.state.cache = SemanticCache(pool, Embedder(settings.embedding_dir))
        app.state.prompts = PromptStore(pool)
        app.state.evals = EvalRunner(
            pool,
            app.state.router,
            app.state.limits,
            app.state.traces,
            settings.inr_per_usd,
        )
        await app.state.evals.fail_unfinished()
        app.state.experiments = Experiments(
            pool,
            app.state.router,
            app.state.limits,
            app.state.traces,
            app.state.cache.embedder,
            settings.inr_per_usd,
        )
        background = [
            asyncio.create_task(app.state.traces.run()),
            asyncio.create_task(app.state.cache.clean_up()),
        ]
        app.state.mcp = start_mcp(pool)
        async with app.state.mcp.session_manager.run():
            # Start-up objects live forever. Without this, Python stops everything for about 0.1 s now
            # and then to check them all for garbage.
            gc.collect()
            gc.freeze()
            yield
        try:  # give the last costs and traces a moment to leave
            async with asyncio.timeout(5):
                await app.state.experiments.drain()
                await app.state.limits.drain()
                await app.state.cache.drain()
                for cap in app.state.caps.values():
                    await cap.drain()
                await app.state.traces.queue.join()
        except TimeoutError:
            log.warning("shut down before all costs and traces were saved")
        for task in background:
            task.cancel()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
app.include_router(eval_router)
app.include_router(admin_router)
app.include_router(metrics_router)
app.include_router(experiments_router)
app.include_router(feedback_router)
app.router.routes.append(Route("/mcp", McpEndpoint()))
app.mount("/dashboard", StaticFiles(directory=Path(__file__).parent / "static", html=True))


@app.exception_handler(GatewayError)
async def gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
    return JSONResponse(exc.body, status_code=exc.status, headers=exc.headers)


@app.get("/", include_in_schema=False)
async def home() -> RedirectResponse:
    return RedirectResponse("/dashboard/")


@app.get("/healthz")
async def healthz(request: Request) -> dict:
    await request.app.state.teams.pool.fetchval("SELECT 1")
    return {"status": "ok", "traces_dropped": request.app.state.traces.dropped}


async def read_chat_request(request: Request) -> dict:
    """Check only what the gateway relies on. Everything else passes through to the provider."""
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        raise bad_request("The body must be valid JSON.") from None
    if not isinstance(body, dict):
        raise bad_request("The body must be a JSON object.")
    # A saved prompt brings its own messages, so the caller's are optional then.
    messages = body.get("messages") or ([] if body.get("prompt") else None)
    if not isinstance(messages, list) or not (messages or body.get("prompt")):
        raise bad_request("'messages' must be a non-empty list.")
    if not all(isinstance(m, dict) and isinstance(m.get("role"), str) for m in messages):
        raise bad_request("Each message must be an object with a 'role'.")
    if not isinstance(body.get("stream", False), (bool, type(None))):
        raise bad_request("'stream' must be true or false.")
    body["model"] = str(body.get("model") or "auto")
    return body


def trace_headers(trace: Trace) -> dict[str, str]:
    headers = {
        "X-Request-Id": trace.id,
        "X-Tomato-Provider": trace.provider,
        "X-Tomato-Model": trace.model,
        "X-Tomato-Attempts": str(sum(not c.get("skipped") for c in trace.calls)),
        "Server-Timing": ", ".join(f"{name};dur={ms}" for name, ms in trace.steps.items()),
        "X-Tomato-Cache": {True: "hit", False: "miss", None: "skip"}[trace.cache_hit],
    }
    if trace.prompt_version:
        headers["X-Tomato-Prompt-Version"] = str(trace.prompt_version)
    if trace.redactions:
        headers["X-Tomato-Redacted"] = ",".join(sorted(trace.redactions))
    return headers


async def guard_call(
    state, purpose: str, body: dict, policy: str, failing: set[str], trace: Trace
) -> dict:
    """An extra model call made by a guardrail. The team pays for it, and the trace shows it."""
    calls: list[dict] = []
    try:
        reply, model = await state.router.complete(body, policy, failing, calls)
    finally:
        trace.guard_calls += [{**call, "purpose": purpose} for call in calls]
    trace.add_usage(reply.get("usage"), model, state.settings.inr_per_usd)
    return reply


async def ask_about_topics(state, team: Team, body: dict, failing: set[str], trace: Trace) -> None:
    text = topics.user_text(body)
    if not team.blocked_topics or not text.strip():
        return
    check = topics.check_request(text, team.blocked_topics)
    reply = await guard_call(state, "topic_check", check, "fastest", failing, trace)
    topic = topics.read_verdict(reply, team.blocked_topics)
    if topic is not None:
        raise topics.blocked(topic)


def send_whole(reply: dict, body: dict, trace: Trace):
    """Send a finished reply, as one short stream if the caller asked for a stream."""
    trace.status = "ok"
    if not body.get("stream"):
        return JSONResponse(reply, headers=trace_headers(trace))
    trace.first_token_ms = trace.elapsed_ms()
    events = [sse_event(chunk, wants_usage(body)) for chunk in json_output.as_chunks(reply)]
    return StreamingResponse(
        iter([*events, "data: [DONE]\n\n"]),
        media_type="text/event-stream",
        headers=trace_headers(trace),
    )


async def complete_json(
    state, body: dict, validator, policy: str, failing: set[str], trace: Trace
) -> tuple[dict, Model]:
    """Get a reply that matches the schema, asking the model to repair it once if needed."""
    body = {**body, "stream": False}
    reply, model = await state.router.complete(body, policy, failing, trace.calls)
    trace.served_by(model)
    trace.add_usage(reply.get("usage"), model, state.settings.inr_per_usd)
    problem = json_output.find_problem(reply, validator)
    if problem:
        repair = json_output.repair_request(body, reply, problem, model.name)
        first_usage = reply.get("usage") or {}
        reply = await guard_call(state, "json_repair", repair, policy, failing, trace)
        if json_output.find_problem(reply, validator):
            raise json_output.schema_failed()
        usage = reply.get("usage") or {}
        fields = ("prompt_tokens", "completion_tokens", "total_tokens")
        reply["usage"] = {f: (first_usage.get(f) or 0) + (usage.get(f) or 0) for f in fields}
    return reply, model


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state = request.app.state
    team = await state.teams.authenticate(request.headers.get("authorization"))
    body = await read_chat_request(request)
    body, prompt = await state.prompts.expand(team.id, body)
    validator = json_output.get_validator(body)
    body, redactions = redact_request(
        body, team.hide_people
    )  # from here on, nothing sees the personal details
    failing = parse_chaos(request.headers.get("x-tomato-chaos"))
    policy = team.routing_policy
    streamed = bool(body.get("stream"))
    trace = Trace(team.id, body["model"], policy, streamed, redactions=redactions)
    if prompt:
        trace.prompt_name, trace.prompt_version = prompt.name, prompt.version

    hold = None
    handed_over = False
    try:
        hold = await state.limits.admit(team, body, trace.id)
        trace.step("limits")
        topic = topics.find_word(topics.user_text(body), team.blocked_topics)
        if topic is not None:
            raise topics.blocked(topic)

        body, shadow = await state.experiments.assign(team, body, trace)
        lookup = None
        # A hidden detail could matter to the answer, and a chaos test must reach the providers.
        skip = redactions or failing or request.headers.get("x-tomato-cache") == "skip"
        if not skip:
            hit, lookup = await state.cache.find(team, body, trace.step)
            if hit:
                trace.cache_hit = True
                trace.provider, trace.model = hit.provider, hit.model
                trace.cost_inr, trace.prompt_tokens, trace.completion_tokens = 0, 0, 0
                response = send_whole(as_reply(hit), body, trace)
                response.headers["X-Tomato-Cache-Similarity"] = str(hit.similarity)
                return response
            trace.cache_hit = False if lookup else None

        await ask_about_topics(state, team, body, failing, trace)
        trace.step("topics")

        if validator:
            reply, model = await complete_json(state, body, validator, policy, failing, trace)
            if lookup:
                state.cache.store(team, lookup, reply, model.provider, model.name)
            if shadow:
                state.experiments.shadow(team, body, shadow, trace, answer_text(reply))
            return send_whole(reply, body, trace)

        if streamed:
            first, rest, model = await state.router.stream(body, policy, failing, trace.calls)
            trace.step("provider")
            trace.first_token_ms = trace.elapsed_ms()
            trace.served_by(model)
            events = to_sse(first, rest, body, model, trace, hold, team, lookup, shadow, state)
            handed_over = True  # to_sse finishes the trace when the stream ends
            headers = {**trace_headers(trace), "Cache-Control": "no-cache"}
            return StreamingResponse(events, media_type="text/event-stream", headers=headers)

        reply, model = await state.router.complete(body, policy, failing, trace.calls)
        trace.step("provider")
        trace.served_by(model)
        trace.add_usage(reply.get("usage"), model, state.settings.inr_per_usd)
        if lookup:
            state.cache.store(team, lookup, reply, model.provider, model.name)
        if shadow:
            state.experiments.shadow(team, body, shadow, trace, answer_text(reply))
        return send_whole(reply, body, trace)
    except GatewayError as exc:
        trace.status = "error"
        trace.error_code = exc.body["error"]["code"]
        exc.headers["X-Request-Id"] = trace.id
        raise
    finally:
        if not handed_over:
            finish(state, trace, hold)


def finish(state, trace: Trace, hold: Hold | None) -> None:
    """The end of the hot path. Both steps run in the background, so nothing waits here."""
    trace.add_empty_answers(state.settings.models, state.settings.inr_per_usd)
    if hold:
        tokens = (trace.prompt_tokens or 0) + (trace.completion_tokens or 0)
        state.limits.settle(hold, trace.cost_inr or 0, tokens)
    state.traces.finish(trace)


async def to_sse(
    first: dict,
    rest: AsyncIterator[dict],
    body: dict,
    model: Model,
    trace: Trace,
    hold: Hold,
    team: Team,
    lookup: Lookup | None,
    shadow: str | None,
    state,
) -> AsyncIterator[str | bytes]:
    show_usage = wants_usage(body)
    usage = first.get("usage")
    chunks = 1
    text, finish_reason = "", None

    def remember(chunk: dict) -> None:
        nonlocal text, finish_reason
        for choice in (chunk.get("choices") or [])[:1]:
            text += (choice.get("delta") or {}).get("content") or ""
            finish_reason = choice.get("finish_reason") or finish_reason

    try:
        remember(first)
        yield sse_event(first, show_usage)
        async for chunk in rest:
            chunks += 1
            remember(chunk)
            usage = chunk.get("usage") or usage  # the last one seen is the final count
            yield sse_event(chunk, show_usage)
        trace.status = "ok"
        if lookup:
            choice = {"message": {"content": text}, "finish_reason": finish_reason}
            state.cache.store(team, lookup, {"choices": [choice]}, model.provider, model.name)
        if shadow:
            state.experiments.shadow(team, body, shadow, trace, text)
        yield "data: [DONE]\n\n"
    except ProviderError as exc:
        # The client already has part of the reply, so switching provider would garble it.
        log.warning("stream broke part way: %s", exc)
        trace.status = "interrupted"
        trace.error_code = "stream_interrupted"
        error = {"message": "The provider's stream broke.", "type": "upstream_error"}
        yield f"data: {json.dumps({'error': {**error, 'code': 'stream_interrupted'}})}\n\n"
    finally:
        if not usage:
            # Usage comes last, so it is missing if the stream was cut short. The provider still
            # bills for what it wrote. A chunk is roughly one token.
            trace.usage_estimated = True
            usage = {"prompt_tokens": estimate_prompt_tokens(body), "completion_tokens": chunks}
        trace.add_usage(usage, model, state.settings.inr_per_usd)
        finish(state, trace, hold)
        await rest.aclose()  # also stops the provider call if the client disconnects


def wants_usage(body: dict) -> bool:
    return bool((body.get("stream_options") or {}).get("include_usage"))


def sse_event(chunk: dict, show_usage: bool) -> bytes:
    """We always request usage upstream, so hide it from clients that did not ask for it."""
    if not show_usage and "usage" in chunk:
        if not chunk.get("choices"):
            return b""
        chunk = {k: v for k, v in chunk.items() if k != "usage"}
    return b"data: " + orjson.dumps(chunk) + b"\n\n"
