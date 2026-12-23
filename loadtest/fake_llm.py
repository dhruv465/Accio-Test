"""A fake LLM provider for the load test. It streams 40 pieces of text over about two seconds.

Every piece carries the time it was sent, so the load test can work out what the gateway added.
"""

import asyncio
import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

FIRST_TEXT_SECONDS = 0.3
PIECES = 40
GAP_SECONDS = 0.04

app = FastAPI()


@app.post("/chat/completions")
async def chat(request: Request) -> StreamingResponse:
    arrived = time.time()
    body = await request.json()

    def event(choices: list, **extra) -> str:
        chunk = {"id": "fake", "object": "chat.completion.chunk", "created": int(arrived)}
        return f"data: {json.dumps({**chunk, 'model': body['model'], 'choices': choices, **extra})}\n\n"

    def piece(text: str | None, finish: str | None = None) -> str:
        delta = {"content": text} if text else {}
        return event([{"index": 0, "delta": delta, "finish_reason": finish}])

    async def events():
        await asyncio.sleep(FIRST_TEXT_SECONDS)
        yield piece(f"{arrived:.6f} {time.time():.6f} ")
        for _ in range(PIECES - 1):
            await asyncio.sleep(GAP_SECONDS)
            yield piece(f"{time.time():.6f} ")
        yield piece(None, "stop")
        usage = {"prompt_tokens": 20, "completion_tokens": PIECES, "total_tokens": 20 + PIECES}
        yield event([], usage=usage)
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")
