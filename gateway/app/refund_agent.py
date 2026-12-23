"""A customer support agent that handles refunds. Run with: uvicorn app.refund_agent:app

It is an ordinary client of the gateway: it has its own team and key, and every model call goes
through /v1/chat/completions. The model decides what to do, but the refund rules are in code. No
wording in a chat can get a refund that `issue_refund` does not allow.
"""

import json
import logging
import os
import uuid
from collections import Counter
from contextlib import asynccontextmanager

import asyncpg
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .errors import GatewayError, bad_request
from .pii import redact
from .teams import TeamStore

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("refund_agent")

TEAM = "refund-agent"
MAX_STEPS = 6  # model calls for one customer message
MAX_MESSAGE = 2000
MAX_HISTORY = 60  # messages in one conversation
REFUND_DAYS = 7
APPROVAL_ABOVE_INR = 1000

INSTRUCTIONS = f"""You are the refund assistant of Tomato, a food delivery app in India.
Help with refunds only. Be short and kind, and answer in the customer's language.
Ask for the order ID if you do not have it, and look the order up before you say anything about it.
Ask what went wrong before you issue a refund.
Rules: delivered orders can be refunded for {REFUND_DAYS} days. Cancelled orders can be refunded.
Refunds above {APPROVAL_ABOVE_INR} rupees are sent to a person for approval.
Never promise a refund before issue_refund says it was done. If it refuses, explain why."""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_order",
            "description": "Look up an order by its ID, such as ORD-1001.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "issue_refund",
            "description": "Refund all or part of an order. Checks the rules and may refuse.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "amount_inr": {"type": "integer", "description": "Whole rupees"},
                    "reason": {"type": "string"},
                },
                "required": ["order_id", "amount_inr", "reason"],
            },
        },
    },
]


async def get_order(conn: asyncpg.Connection, session: uuid.UUID, args: dict) -> dict:
    """The result goes to the model, so the customer's name is left out."""
    row = await conn.fetchrow(
        """SELECT o.id, o.items, o.amount_inr, o.status, o.delivered_days_ago,
                  COALESCE(r.amount_inr, 0) AS refunded_inr
           FROM orders o LEFT JOIN refunds r ON r.order_id = o.id AND r.session_id = $2
           WHERE o.id = $1""",
        str(args.get("order_id", "")).strip().upper(),
        session,
    )
    return dict(row) if row else {"error": "No order with this ID."}


async def issue_refund(conn: asyncpg.Connection, session: uuid.UUID, args: dict) -> dict:
    order = await get_order(conn, session, args)
    amount = args.get("amount_inr")
    if "error" in order:
        return order
    if order["refunded_inr"]:
        return {"refused": f"Already refunded {order['refunded_inr']} rupees."}
    if order["status"] == "preparing":
        return {"refused": "The order is still being prepared."}
    if order["status"] == "delivered" and order["delivered_days_ago"] > REFUND_DAYS:
        return {"refused": f"Delivered more than {REFUND_DAYS} days ago."}
    if type(amount) is not int or not 1 <= amount <= order["amount_inr"]:
        return {"refused": f"The amount must be from 1 to {order['amount_inr']} whole rupees."}
    if amount > APPROVAL_ABOVE_INR:
        return {"needs_approval": "Too large for the assistant. A person will review it."}
    done = await conn.fetchval(
        """INSERT INTO refunds (session_id, order_id, amount_inr, reason)
           VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING RETURNING amount_inr""",
        session,
        order["id"],
        amount,
        str(args.get("reason", ""))[:500],
    )
    return {"refunded_inr": done} if done else {"refused": "Already refunded."}


async def run_tool(pool: asyncpg.Pool, session: uuid.UUID, call: dict) -> tuple[dict, dict]:
    """Return the arguments and the result. A mistake by the model is a result it can read."""
    tool = {"get_order": get_order, "issue_refund": issue_refund}.get(call["function"]["name"])
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
    except ValueError:
        args = None
    if tool is None or not isinstance(args, dict):
        return {}, {"error": "Unknown tool, or arguments that are not a JSON object."}
    async with pool.acquire() as conn:
        return args, await tool(conn, session, args)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with (
        asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=5) as pool,
        httpx.AsyncClient(base_url=os.environ["GATEWAY_URL"], timeout=90) as gateway,
    ):
        app.state.pool = pool
        app.state.gateway = gateway
        app.state.api_key = await new_key(pool)
        yield


async def new_key(pool: asyncpg.Pool) -> str:
    """A fresh key at every start, kept in memory only. The keys from earlier starts stop working."""
    teams = TeamStore(pool)
    team_id = await pool.fetchval("SELECT id FROM teams WHERE name = $1", TEAM)
    if team_id is None:
        # Anyone can use the demo, so its team has limits.
        _, api_key = await teams.create(name=TEAM, rpm=60, budget_inr=100, hide_people=True)
        return api_key
    await pool.execute(
        "UPDATE api_keys SET revoked_at = now() WHERE team_id = $1 AND revoked_at IS NULL", team_id
    )
    return await teams.add_key(team_id)


app = FastAPI(title="Tomato refund agent", lifespan=lifespan)


@app.exception_handler(GatewayError)
async def show_error(_: Request, exc: GatewayError) -> JSONResponse:
    return JSONResponse(exc.body, status_code=exc.status)


async def ask_model(state, messages: list[dict]) -> tuple[dict, dict]:
    response = await state.gateway.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {state.api_key}"},
        json={
            "model": "auto",
            "messages": [{"role": "system", "content": INSTRUCTIONS}, *messages],
            "tools": TOOLS,
        },
    )
    trace = {
        "trace_id": response.headers.get("x-request-id"),
        "provider": response.headers.get("x-tomato-provider"),
    }
    if response.status_code != 200:
        error = response.json().get("error", {})
        log.warning("the gateway refused a call: %s", error.get("code"))
        raise GatewayError(
            response.status_code,
            error.get("message", "The assistant is not available."),
            error.get("type", "upstream_error"),
            error.get("code", "gateway_error"),
        )
    return response.json()["choices"][0]["message"], trace


@app.post("/api/agent/refund")
async def chat(request: Request) -> dict:
    """Body: {"message": "...", "session_id": from the last reply, to continue a conversation}"""
    state = request.app.state
    try:
        body = json.loads(await request.body())
        text = body["message"].strip()
        session = uuid.UUID(body["session_id"]) if body.get("session_id") else None
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise bad_request(
            "Send a JSON object with a 'message' and an optional 'session_id'."
        ) from None
    if not 0 < len(text) <= MAX_MESSAGE:
        raise bad_request(f"'message' must have 1 to {MAX_MESSAGE} characters.")

    if session is None:
        session, messages = uuid.uuid4(), []
        await state.pool.execute("INSERT INTO agent_sessions VALUES ($1, '[]')", session)
    else:
        saved = await state.pool.fetchval(
            "SELECT messages FROM agent_sessions WHERE id = $1", session
        )
        if saved is None:
            raise bad_request("No conversation with this 'session_id'.")
        messages = json.loads(saved)
    if len(messages) >= MAX_HISTORY:
        raise bad_request("This conversation is too long. Please start a new one.")

    # The gateway would hide personal details too, but this conversation is also stored here.
    messages.append({"role": "user", "content": redact(text, Counter(), people=True)})
    steps, calls = [], []
    reply = "Sorry, I could not finish this. Please try again, or ask for a person."
    for _ in range(MAX_STEPS):
        message, call = await ask_model(state, messages)
        calls.append(call)
        messages.append(message)
        if not message.get("tool_calls"):
            reply = message.get("content") or reply
            break
        for tool_call in message["tool_calls"]:
            args, result = await run_tool(state.pool, session, tool_call)
            steps.append(
                {"tool": tool_call["function"]["name"], "arguments": args, "result": result}
            )
            messages.append(
                {"role": "tool", "tool_call_id": tool_call["id"], "content": json.dumps(result)}
            )
    await state.pool.execute(
        "UPDATE agent_sessions SET messages = $2 WHERE id = $1", session, json.dumps(messages)
    )
    return {"session_id": str(session), "reply": reply, "steps": steps, "model_calls": calls}


@app.get("/api/agent/orders")
async def list_orders(request: Request) -> dict:
    """The mock orders, so that a visitor knows what to ask about."""
    rows = await request.app.state.pool.fetch("SELECT * FROM orders ORDER BY id")
    return {"orders": [dict(row) for row in rows]}
