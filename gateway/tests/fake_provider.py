"""A stand-in for an LLM provider. The base URL picks the behaviour: /<mode>/chat/completions."""

import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
seen: list[dict] = []  # request bodies, so tests can check what the gateway sent
modes: dict[str, str] = {}  # provider name -> behaviour, "ok" by default
scripted: list[dict] = []  # whole reply messages to give, in order
replies: list[str] = []  # reply texts to give, in order, instead of "hi from ..."
answers: dict[tuple[str, str], str] = {}  # (provider, last message) -> reply
fail_once: dict[str, tuple[int, dict]] = {}  # provider name -> (status, headers) for one call

USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
TOOL_CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "get_order", "arguments": '{"order_id": "ORD-1"}'},
}


@app.post("/{provider}/chat/completions")
async def chat(provider: str, request: Request):
    body = await request.json()
    seen.append({"provider": provider, **body})
    mode = modes.get(provider, "ok")
    if provider in fail_once:
        status, headers = fail_once.pop(provider)
        return JSONResponse({"error": {"message": "fake"}}, status_code=status, headers=headers)
    if mode == "slow":
        await asyncio.sleep(1)
    if mode.isdigit():
        return JSONResponse({"error": {"message": "fake"}}, status_code=int(mode))

    base = {"id": "chatcmpl-1", "created": 1, "model": body["model"]}
    use_tool = bool(body.get("tools"))
    if not body.get("stream"):
        asked = body["messages"][-1]["content"]
        text = answers.get((provider, asked)) or f"hi from {provider}"
        text = replies.pop(0) if replies else text
        message = {"role": "assistant", "content": None if use_tool else text}
        if mode == "empty":
            message = {"role": "assistant", "content": "", "reasoning": "hmm"}
        if use_tool:
            message["tool_calls"] = [TOOL_CALL]
        if scripted:
            message = {"role": "assistant", "content": None, **scripted.pop(0)}
        reason = "tool_calls" if message.get("tool_calls") else "stop"
        choice = {"index": 0, "message": message, "finish_reason": reason}
        return {**base, "object": "chat.completion", "choices": [choice], "usage": USAGE}

    async def events():
        def chunk(delta, finish=None):
            choice = {"index": 0, "delta": delta, "finish_reason": finish}
            data = {**base, "object": "chat.completion.chunk", "choices": [choice]}
            return f"data: {json.dumps(data)}\n\n"

        if mode == "empty-stream":
            yield "data: [DONE]\n\n"
            return
        if mode == "empty":
            yield chunk({"role": "assistant", "content": ""})
            yield chunk({"reasoning": "hmm"})
        elif use_tool:
            head = {**TOOL_CALL, "index": 0, "function": {"name": "get_order", "arguments": ""}}
            yield chunk({"role": "assistant", "tool_calls": [head]})
            for part in ('{"order_id":', ' "ORD-1"}'):
                yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
        else:
            yield chunk({"role": "assistant", "content": "hi "})
            if mode == "break-midway":
                return
            if mode == "slow-stream":
                await asyncio.sleep(0.5)
            yield chunk({"content": f"from {provider}"})
        yield chunk({}, "tool_calls" if use_tool else "stop")
        usage = {**base, "object": "chat.completion.chunk", "choices": [], "usage": USAGE}
        yield f"data: {json.dumps(usage)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")
