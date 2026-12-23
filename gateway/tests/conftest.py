"""Runs the real gateway on a real port, against a real Postgres and fake providers."""

import asyncio
import os
import socket
from pathlib import Path

import asyncpg
import httpx
import pytest
import uvicorn
from redis.asyncio import Redis

from app.migrate import migrate

from . import fake_provider

ROOT = Path(__file__).resolve().parents[2]
ADMIN_URL = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/postgres"
)
TEST_DB = "tomato_test"
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


async def serve(app) -> tuple[uvicorn.Server, asyncio.Task, str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if task.done():
            await task
            raise RuntimeError("server did not start")
        await asyncio.sleep(0.01)
    return server, task, f"http://127.0.0.1:{sock.getsockname()[1]}"


@pytest.fixture(scope="session")
async def gateway_url():
    admin = await asyncpg.connect(ADMIN_URL)
    await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
    await admin.execute(f"CREATE DATABASE {TEST_DB}")
    await admin.close()
    database_url = ADMIN_URL.rsplit("/", 1)[0] + f"/{TEST_DB}"
    await migrate(database_url, ROOT / "db/migrations")

    async with Redis.from_url(REDIS_URL) as redis:
        await redis.flushdb()

    fake, fake_task, fake_url = await serve(fake_provider.app)
    os.environ.update(
        DATABASE_URL=database_url,
        REDIS_URL=REDIS_URL,
        # Fixed prices, so a real price change does not change which provider the tests expect.
        MODELS_CONFIG=str(Path(__file__).with_name("models.json")),
        EVAL_HOOKS_ENABLED="true",
        ADMIN_TOKEN="admin-test",
        VIEWER_TOKEN="viewer-test",
        EMBEDDING_DIR=os.environ.get("EMBEDDING_DIR", str(ROOT / "model/onnx")),
    )
    for name in ("gemini", "openai", "groq"):
        os.environ[f"{name.upper()}_API_KEY"] = "fake"
        os.environ[f"{name.upper()}_BASE_URL"] = f"{fake_url}/{name}"

    from app.main import app

    server, task, url = await serve(app)
    yield url
    server.should_exit = fake.should_exit = True
    await asyncio.gather(task, fake_task)


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    monkeypatch.setattr("app.routing.BACKOFF_SECONDS", 0.001)
    monkeypatch.setattr("app.evals.RETRY_WAITS", [0.001, 0.001])
    fake_provider.seen.clear()
    fake_provider.modes.clear()
    fake_provider.fail_once.clear()
    fake_provider.replies.clear()
    fake_provider.scripted.clear()
    fake_provider.answers.clear()
    from app.main import app

    if hasattr(app.state, "router"):
        app.state.router.breakers.clear()


@pytest.fixture
async def http(gateway_url):
    async with httpx.AsyncClient(base_url=gateway_url) as client:
        yield client


@pytest.fixture
async def api_key(http):
    return (await http.post("/api/eval/team")).json()["api_key"]
