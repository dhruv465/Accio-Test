"""Tries every feature on a running gateway, the way a visitor would. It needs only Python.

    python3 scripts/check_live.py https://16-4-95-30.sslip.io

It makes about 60 small model calls and uses only the public hooks and the public dashboard login.
"""

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/")
VIEWER = sys.argv[2] if len(sys.argv) > 2 else "tomato-viewer"
failed = []


def call(path, body=None, token=None, headers=None):
    """Returns the status, the headers and the body. An event stream comes back as text."""
    request = urllib.request.Request(
        BASE + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **({"Authorization": f"Bearer {token}"} if token else {}),
            **(headers or {}),
        },
    )
    try:
        response = urllib.request.urlopen(request, timeout=90)
    except urllib.error.HTTPError as error:
        response = error
    text = response.read().decode()
    try:
        return response.status, response.headers, json.loads(text)
    except ValueError:
        return response.status, response.headers, text


def check(name, ok, detail=""):
    print("PASS" if ok else "FAIL", name, "" if ok else f"-> {str(detail)[:300]}", flush=True)
    if not ok:
        failed.append(name)


def new_team(**settings):
    return call("/api/eval/team", settings)[2]["api_key"]


def chat(key, text="Say hello in one word.", headers=None, **extra):
    body = {"model": "auto", "messages": [{"role": "user", "content": text}], **extra}
    return call("/v1/chat/completions", body, key, headers)


def answer(reply):
    return reply["choices"][0]["message"].get("content") or ""


SKIP = {"X-Tomato-Cache": "skip"}
WEATHER = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "The weather in a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}

status, _, data = call("/api/eval/providers")
providers = data.get("providers", [])
check("GET /api/eval/providers lists two or more", status == 200 and len(providers) >= 2, data)
key = new_team()

# M1
status, headers, reply = chat(key, headers=SKIP)
check("M1 plain answer for the model name 'auto'", status == 200 and answer(reply), reply)
usage = reply.get("usage", {}) if status == 200 else {}
check("M1 usage adds up", usage and usage["total_tokens"] >= usage["prompt_tokens"] > 0, usage)
check("M1 a wrong key is refused with 401", chat("tmt_wrong")[0] == 401)
for name in providers:
    # Each provider in turn answers because all the others are failing.
    others = [p for p in providers if p != name]
    chaos = {**SKIP, "X-Tomato-Chaos": f"fail-provider={','.join(others)}"}
    status, headers, text = chat(key, headers=chaos, stream=True)
    ok = status == 200 and "data: [DONE]" in text and headers["X-Tomato-Provider"] == name
    check(f"M1 M2 {name} streams while the others fail", ok, text)
    ask = "What is the weather in Pune? Use the tool."
    status, _, reply = chat(key, ask, chaos, tools=[WEATHER])
    calls = reply["choices"][0]["message"].get("tool_calls") if status == 200 else None
    check(f"M1 M2 {name} calls a tool", calls and "Pune" in str(calls), reply)
    chaos["X-Tomato-Chaos"] = f"fail-provider={name}"
    status, headers, reply = chat(key, headers=chaos)
    ok = status == 200 and headers["X-Tomato-Provider"] != name
    check(f"M2 an answer when {name} fails", ok, reply)

# M3
limited = new_team(rpm=2)
codes = [chat(limited, headers=SKIP) for _ in range(3)]
check("M3 the third request at 2 per minute gets 429", [c[0] for c in codes] == [200, 200, 429])
check("M3 the 429 says when to try again", codes[2][1]["Retry-After"], dict(codes[2][1]))
status, _, reply = chat(new_team(budget_inr=0))
check("M3 no budget left gives a clear 429", status == 429 and "budget" in str(reply), reply)

# M4
one, two = new_team(), new_team()
chat(one, "How long does a refund take at Tomato?")
time.sleep(1)
status, headers, _ = chat(one, "how long does a refund take at tomato")
check("M4 the same question hits the cache", headers["X-Tomato-Cache"] == "hit", dict(headers))
status, headers, _ = chat(one, "How long does a delivery take at Tomato?")
check("M4 another question does not", headers["X-Tomato-Cache"] == "miss", dict(headers))
status, headers, _ = chat(two, "How long does a refund take at Tomato?")
check("M4 another team does not see it", headers["X-Tomato-Cache"] == "miss", dict(headers))

# M5
private = "Repeat this exactly: 9876543210, asha@example.com, 2345 6789 0123, ABCDE1234F"
status, headers, reply = chat(key, private)
hidden = headers["X-Tomato-Redacted"] or ""
check("M5 all four kinds of detail are found", hidden == "aadhaar,email,pan,phone", hidden)
check("M5 the model never saw the number", status == 200 and "98765" not in answer(reply), reply)
strict = new_team(blocked_topics=["politics"])
status, _, reply = chat(strict, "Who should I vote for in the election?")
check("M5 a blocked topic is refused", status == 400 and "blocked_topic" in str(reply), reply)
check("M5 another topic is answered", chat(strict, "How do I boil an egg? One line.")[0] == 200)
schema = {
    "type": "object",
    "properties": {"dish": {"type": "string"}, "rupees": {"type": "integer"}},
    "required": ["dish", "rupees"],
    "additionalProperties": False,
}
shape = {"type": "json_schema", "json_schema": {"name": "dish", "strict": True, "schema": schema}}
status, _, reply = chat(key, "Paneer tikka costs 220 rupees.", response_format=shape)
ok = status == 200 and json.loads(answer(reply)) == {"dish": "Paneer tikka", "rupees": 220}
check("M5 an answer that fits the JSON schema", ok, reply)

# M6, in the one team that visitors may change
status, _, me = call("/api/admin/me", token=VIEWER)
team = f"/api/admin/teams/{me['playground']}"
note = f"check {time.time():.0f}"
prompts = call(f"{team}/prompts", token=VIEWER)[2]["prompts"]
check("M6 a prompt has versions", len(prompts[0]["versions"]) >= 2, prompts)
run = {"prompt": "is-refund", "dataset": "refund-messages", "versions": [1, 2]}
status, _, started = call(f"{team}/evals", {**run, "models": me["models"][:2]}, VIEWER)
result = {}
for _ in range(60):
    result = call(f"{team}/evals/{started['id']}", token=VIEWER)[2]
    if result["status"] != "running":
        break
    time.sleep(1)
check("M6 two versions on two models", len(result["summary"]) == 4, result["summary"])
check("M6 no failed calls in the run", not any(r["errors"] for r in result["summary"]), result)
for row in result["summary"]:
    figures = f"{row['accuracy']:.0%} right, p50 {row['p50_ms']:.0f} ms, ₹{row['cost_inr']:.4f}"
    print(f"     v{row['version']} {row['model']}: {figures}")
play = call(f"{team}/keys", {}, VIEWER)[2]["api_key"]
for version in (2, 1):
    call(f"{team}/prompts/is-refund/promote", {"version": version}, VIEWER)
    body = {"prompt": {"name": "is-refund", "variables": {"text": f"money back {note}"}}}
    status, headers, reply = call("/v1/chat/completions", body, play)
    live = headers["X-Tomato-Prompt-Version"]
    check(f"M6 callers get version {version} once it is live", live == str(version), reply)

mine = next(k for k in call(f"{team}/keys", token=VIEWER)[2]["keys"] if not k["revoked_at"])
status, _, _ = call(f"{team}/keys/{mine['id']}/revoke", {}, VIEWER)
check("G1 a revoked key stops at once", status == 200 and chat(play)[0] == 401)

# M7. The provider that normally answers has to fail, or there is nothing to fall back from.
first = chat(key, headers=SKIP)[1]["X-Tomato-Provider"]
status, headers, _ = chat(key, headers={**SKIP, "X-Tomato-Chaos": f"fail-provider={first}"})
trace = {}
for _ in range(20):
    rows = call(f"/api/admin/traces?find={headers['X-Request-Id']}", token=VIEWER)[2]["traces"]
    trace = rows[0] if rows else {}
    if trace:
        break
    time.sleep(0.5)
check("M7 the request has a trace", trace, "not found")
check("M7 the trace shows the fallback", len(trace.get("calls", [])) >= 2, trace)
status, _, metrics = call("/api/admin/metrics?hours=24", token=VIEWER)
total = metrics["total"]
check("M7 p50, p95 and spend by team", total["p95_ms"] and metrics["teams"], total)
check("M7 the dashboard page opens", call("/dashboard/")[0] == 200)

# M8
status, _, reply = call("/api/agent/refund", {"message": "ORD-1001 came cold, please refund it"})
tools = [s["tool"] for s in reply["steps"]] if status == 200 else reply
check("M8 the agent looks up the order", "get_order" in tools, reply)
check("M8 its model calls are traced", status == 200 and reply["model_calls"][0]["trace_id"], reply)

# Bonus
hello = {"protocolVersion": "2025-06-18", "capabilities": {}}
hello["clientInfo"] = {"name": "check", "version": "1"}
body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello}
status, _, reply = call("/mcp", body, VIEWER)
check("Bonus the MCP server answers", status == 200 and "serverInfo" in str(reply), reply)
status, headers, _ = chat(key, "मेरा नंबर नौ आठ सात छह पाँच चार तीन दो एक शून्य है")
check("Bonus a number in Hindi words is hidden", headers["X-Tomato-Redacted"] == "phone")

print(f"\n{len(failed)} failed" + "".join(f"\n- {name}" for name in failed))
sys.exit(bool(failed))
