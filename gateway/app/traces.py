"""Records what happened to each request, without ever making the request wait.

request -> in-memory queue -> Redis stream -> trace worker -> Postgres
"""

import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .config import Model

log = logging.getLogger("gateway.traces")

STREAM = "traces"
STREAM_MAX_LENGTH = 100_000  # if the worker is down for long, Redis drops the oldest traces
QUEUE_SIZE = 10_000
BATCH_SIZE = 200


@dataclass
class Trace:
    team_id: int
    requested_model: str
    policy: str
    streamed: bool
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    provider: str | None = None
    model: str | None = None
    status: str = "client_left"  # stays this way if the client leaves before we finish
    error_code: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    usage_estimated: bool = False
    cost_inr: float | None = None
    latency_ms: float = 0.0
    first_token_ms: float | None = None
    fell_back: bool = False
    cache_hit: bool | None = None  # None: the cache was not used
    redactions: dict[str, int] = field(default_factory=dict)
    prompt_name: str | None = None
    prompt_version: int | None = None
    experiment_id: int | None = None
    variant: str | None = None  # "a" or "b"
    similarity: float | None = None  # a shadow answer, compared with the real one
    calls: list[dict] = field(default_factory=list)
    guard_calls: list[dict] = field(default_factory=list)  # topic checks and JSON repairs
    steps: dict[str, float] = field(default_factory=dict)  # where the time went, in ms

    def __post_init__(self):
        self._started = self._last_step = time.perf_counter()

    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self._started) * 1000, 2)

    def step(self, name: str) -> None:
        """Record the time since the last step under this name."""
        now = time.perf_counter()
        self.steps[name] = round((now - self._last_step) * 1000, 2)
        self._last_step = now

    def served_by(self, model: Model) -> None:
        self.provider = model.provider
        self.model = model.name
        self.fell_back = self.calls[0]["provider"] != model.provider

    def add_usage(self, usage: dict | None, model: Model, inr_per_usd: float) -> None:
        if not usage:
            return
        # Adds up, because topic checks and JSON repairs are extra calls in the same request.
        prompt = usage.get("prompt_tokens") or 0
        # Some providers count hidden reasoning only in the total. It is billed as output.
        total = usage.get("total_tokens") or 0
        completion = max(usage.get("completion_tokens") or 0, total - prompt)
        usd = (
            prompt * model.input_usd_per_million + completion * model.output_usd_per_million
        ) / 1_000_000
        self.prompt_tokens = (self.prompt_tokens or 0) + prompt
        self.completion_tokens = (self.completion_tokens or 0) + completion
        self.cost_inr = round((self.cost_inr or 0) + usd * inr_per_usd, 8)

    def add_empty_answers(self, models: list[Model], inr_per_usd: float) -> None:
        """An empty answer was replaced by another provider's, but its tokens are still billed."""
        by_name = {m.name: m for m in models}
        for call in self.calls + self.guard_calls:
            self.add_usage(call.get("usage"), by_name[call["model"]], inr_per_usd)


class TraceQueue:
    def __init__(self, redis: Redis):
        self.redis = redis
        self.queue: asyncio.Queue[Trace] = asyncio.Queue(QUEUE_SIZE)
        self.dropped = 0

    def finish(self, trace: Trace) -> None:
        """Called at the end of a request. Never waits: if the queue is full, drop and count."""
        trace.latency_ms = trace.elapsed_ms()
        trace.calls = trace.calls + trace.guard_calls
        try:
            self.queue.put_nowait(trace)
        except asyncio.QueueFull:
            self.dropped += 1

    async def run(self) -> None:
        """Background task that moves traces from memory to Redis."""
        while True:
            batch = [await self.queue.get()]
            while len(batch) < BATCH_SIZE and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            try:
                pipe = self.redis.pipeline(transaction=False)
                for trace in batch:
                    data = json.dumps(asdict(trace))
                    pipe.xadd(STREAM, {"data": data}, maxlen=STREAM_MAX_LENGTH, approximate=True)
                await pipe.execute()
            except (RedisError, OSError) as exc:
                self.dropped += len(batch)
                log.warning("lost %d traces: %s", len(batch), type(exc).__name__)
            finally:
                for _ in batch:
                    self.queue.task_done()
