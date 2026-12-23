"""Lets an AI assistant answer questions about the gateway, such as "which team spent the most today?".

It speaks MCP at /mcp, and shows the same numbers as the dashboard. Every tool only reads, and a
trace never holds what a person wrote, so an assistant cannot change or leak anything here.
"""

from typing import Annotated, Any, Literal

import asyncpg
from fastapi import Request
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from .admin import is_admin, read_eval
from .metrics import read_metrics, read_traces

Hours = Annotated[int, Field(ge=1, le=720, description="How many hours to look back")]
LISTED = (
    "id",
    "team",
    "created_at",
    "status",
    "error_code",
    "provider",
    "model",
    "latency_ms",
    "cost_inr",
)
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def build(pool: asyncpg.Pool) -> MCPServer:
    server = MCPServer(
        "tomato-gateway",
        instructions="Speed, errors, spend and single requests of the Tomato AI gateway. "
        "Money is in Indian rupees. Refused requests are limits doing their job, not failures.",
    )

    @server.tool(annotations=READ_ONLY)
    async def usage_summary(hours: Hours = 24) -> dict[str, Any]:
        """Requests, failures, p50 and p95 latency, cache hits and spend: in total, for each team
        and for each model."""
        data = await read_metrics(pool, hours)
        return {key: data[key] for key in ("total", "teams", "models")}

    @server.tool(annotations=READ_ONLY)
    async def find_requests(
        team: Annotated[str, Field(description="A team name. Leave empty for all teams")] = "",
        only: Literal["all", "problems", "fell_back", "cached"] = "all",
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> dict[str, Any]:
        """The latest requests, newest first."""
        rows = await read_traces(pool, team, only, limit=limit)
        return {"requests": [{key: str_or_value(row[key]) for key in LISTED} for row in rows]}

    @server.tool(annotations=READ_ONLY)
    async def explain_request(
        request_id: Annotated[str, Field(min_length=8, description="From the X-Request-Id header")],
    ) -> dict[str, Any]:
        """Everything recorded about one request: each provider that was tried, why it failed, and
        what the request cost."""
        rows = await read_traces(pool, find=request_id, limit=1)
        if not rows:
            return {"error": "No request with this id. New ones can take a few seconds to appear."}
        return {key: str_or_value(value) for key, value in rows[0].items()}

    @server.tool(annotations=READ_ONLY)
    async def compare_prompt_versions(team: str, prompt: str) -> dict[str, Any]:
        """Accuracy, speed and cost of each version of a saved prompt on each model, from its latest
        finished eval. Also says which version is live."""
        run = await pool.fetchrow(
            """SELECT r.id, p.live_version FROM eval_runs r
               JOIN prompts p ON p.id = r.prompt_id JOIN teams t ON t.id = p.team_id
               WHERE t.name = $1 AND p.name = $2 AND r.status = 'done'
               ORDER BY r.id DESC LIMIT 1""",
            team,
            prompt,
        )
        if run is None:
            return {"error": "No finished eval for this team and prompt."}
        return {"live_version": run["live_version"], "results": await read_eval(pool, run["id"])}

    return server


def str_or_value(value):
    """JSON has no type for ids and times."""
    simple = value is None or isinstance(value, (str, int, float, list, dict))
    return value if simple else str(value)


class McpEndpoint:
    """The /mcp address. It takes the same tokens as the dashboard."""

    async def __call__(self, scope, receive, send) -> None:
        request = Request(scope)
        is_admin(request)  # refuses unknown tokens
        await request.app.state.mcp.session_manager.handle_request(scope, receive, send)


def start(pool: asyncpg.Pool) -> MCPServer:
    server = build(pool)
    # Caddy already checks the host name. A web page has no reason to call this, so requests with
    # an Origin header are refused.
    server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(validate_host=False),
    )
    return server
