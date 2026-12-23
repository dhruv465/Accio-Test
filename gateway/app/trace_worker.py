"""Moves traces from the Redis stream into Postgres. Run with: python -m app.trace_worker

A trace is acknowledged only after it is saved. If the worker crashes in between, it reads the
same trace again on restart, and ON CONFLICT DO NOTHING stops a second copy being saved.
"""

import asyncio
import json
import logging
import os
from datetime import datetime

import asyncpg
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

from .traces import BATCH_SIZE, STREAM

log = logging.getLogger("trace_worker")

GROUP = "trace-writers"
CONSUMER = "worker-1"  # a fixed name, so a restarted worker gets its unfinished traces back
WAIT_SECONDS = 5  # how long one read waits for new traces
COLUMNS = [
    "id",
    "created_at",
    "team_id",
    "requested_model",
    "policy",
    "provider",
    "model",
    "streamed",
    "status",
    "error_code",
    "prompt_tokens",
    "completion_tokens",
    "usage_estimated",
    "cost_inr",
    "latency_ms",
    "first_token_ms",
    "fell_back",
    "cache_hit",
    "calls",
    "redactions",
    "prompt_name",
    "prompt_version",
    "experiment_id",
    "variant",
    "similarity",
]
INSERT = (
    f"INSERT INTO traces ({', '.join(COLUMNS)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(COLUMNS) + 1))}) "
    "ON CONFLICT (id) DO NOTHING"
).replace("$14", "$14::float8::numeric")  # cost_inr arrives as a float


def connect(url: str) -> Redis:
    # The client gives up on a reply after 5 seconds by default. A read that waits that long for
    # new traces needs more, or every quiet moment looks like a broken connection.
    return Redis.from_url(url, decode_responses=True, socket_timeout=WAIT_SECONDS + 5)


def to_row(data: str) -> tuple:
    trace = json.loads(data)
    trace["created_at"] = datetime.fromisoformat(trace["created_at"])
    trace["calls"] = json.dumps(trace["calls"])
    trace["redactions"] = json.dumps(trace["redactions"])
    # A trace queued before an update may lack the newest columns.
    return tuple(trace.get(column) for column in COLUMNS)


async def create_group(redis: Redis) -> None:
    try:
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):  # BUSYGROUP means it already exists
            raise


async def save(pool: asyncpg.Pool, entries: list[tuple[str, dict]]) -> None:
    rows = [to_row(fields["data"]) for _, fields in entries if fields]
    try:
        await pool.executemany(INSERT, rows)
    except asyncpg.IntegrityConstraintViolationError:
        # One bad row (say its team was deleted) must not block the rest.
        for row in rows:
            try:
                await pool.execute(INSERT, *row)
            except asyncpg.IntegrityConstraintViolationError as exc:
                log.warning("skipped a trace: %s", type(exc).__name__)


async def process_batch(redis: Redis, pool: asyncpg.Pool, last_id: str, block_ms: int) -> int:
    """last_id '0' reads traces we took but never acknowledged. '>' reads new ones."""
    reply = await redis.xreadgroup(
        GROUP, CONSUMER, {STREAM: last_id}, count=BATCH_SIZE, block=block_ms
    )
    entries = reply[0][1] if reply else []
    if entries:
        await save(pool, entries)
        await redis.xack(STREAM, GROUP, *[entry_id for entry_id, _ in entries])
    return len(entries)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    redis = connect(os.environ["REDIS_URL"])
    async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=2) as pool:
        while True:
            try:
                await create_group(redis)
                while await process_batch(redis, pool, "0", block_ms=1):
                    pass
                while True:
                    await process_batch(redis, pool, ">", block_ms=WAIT_SECONDS * 1000)
                    await asyncio.sleep(0.25)  # lets a few gather, so each save has more work
            except (RedisError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
                log.warning("retrying in 2 seconds: %s", type(exc).__name__)
                await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
