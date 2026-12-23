from contextlib import asynccontextmanager

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from app.main import app

from . import fake_provider
from .test_prompts import ADMIN, AdminTeam, run_eval, team  # noqa: F401
from .test_traces import redis, saved  # noqa: F401


@asynccontextmanager
async def connect(http):
    headers = {"Authorization": "Bearer viewer-test"}
    async with httpx2.AsyncClient(headers=headers) as http_client:
        transport = streamable_http_client(f"{http.base_url}/mcp", http_client=http_client)
        async with Client(transport) as client:

            async def call(tool: str, **arguments) -> dict:
                result = await client.call_tool(tool, arguments)
                assert not result.is_error, result.content
                return result.structured_content

            call.client = client
            yield call


async def test_every_tool_only_reads(http):
    async with connect(http) as assistant:
        tools = (await assistant.client.list_tools()).tools
        assert {t.name for t in tools} == {
            "usage_summary",
            "find_requests",
            "explain_request",
            "compare_prompt_versions",
        }
        assert all(t.annotations.read_only_hint and t.description for t in tools)


async def test_an_assistant_can_follow_a_failure(http, api_key, redis):  # noqa: F811
    async with connect(http) as assistant:
        fake_provider.modes["groq"] = "500"
        response = await http.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": "auto", "messages": [{"role": "user", "content": "my secret plan"}]},
        )
        request_id = response.headers["x-request-id"]
        await saved(redis, request_id)

        found = (await assistant("find_requests", only="fell_back", limit=1))["requests"]
        assert found[0]["id"] == request_id
        trace = await assistant("explain_request", request_id=request_id)
        assert [c["provider"] for c in trace["calls"]] == ["groq", "groq", "gemini"]
        assert "secret" not in str(trace)
        summary = await assistant("usage_summary", hours=1)
        assert summary["total"]["fell_back"] >= 1
        assert trace["team"] in [t["name"] for t in summary["teams"]]


async def test_unknown_names_are_explained(http):
    async with connect(http) as assistant:
        assert "error" in await assistant("explain_request", request_id="00000000")
        assert "error" in await assistant("compare_prompt_versions", team="none", prompt="none")
        result = await assistant.client.call_tool("find_requests", {"limit": 5000})
        assert result.is_error


async def test_eval_results(http, team: AdminTeam):  # noqa: F811
    async with connect(http) as assistant:
        await run_eval(team)
        name = await app.state.teams.pool.fetchval("SELECT name FROM teams WHERE id = $1", team.id)
        data = await assistant("compare_prompt_versions", team=name, prompt="is-refund")
        assert data["live_version"] == 1
        assert {(r["version"], r["items"]) for r in data["results"]} == {(1, 2), (2, 2)}


@pytest.mark.parametrize(
    "headers, status",
    [({}, 401), ({"Authorization": "Bearer wrong"}, 401), ({**ADMIN, "Origin": "http://x"}, 403)],
)
async def test_who_may_connect(http: httpx.AsyncClient, headers, status):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream", **headers}
    assert (await http.post("/mcp", json=body, headers=headers)).status_code == status
