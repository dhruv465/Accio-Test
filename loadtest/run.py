"""Keeps many streams open through the gateway, and measures the time the gateway adds.

Added time = the first text's total time, minus the time the fake provider held the request.
The clocks match because everything runs on one machine.
"""

import argparse
import asyncio
import json
import os
import random
import statistics
import time

import httpx

GATEWAY = os.environ.get("GATEWAY_URL", "http://gateway:8000")
VIEWER_TOKEN = os.environ.get("VIEWER_TOKEN", "tomato-viewer")
WORDS = (
    "apple bridge candle desert engine forest guitar harbour island jacket kettle ladder market "
    "needle orange pencil quartz river saddle temple umbrella valley window yellow zebra"
).split()


def question() -> str:
    """Different every time, so the cache is searched but never has the answer."""
    return f"Write a story about a {' and a '.join(random.sample(WORDS, 5))}."


async def one_stream(client: httpx.AsyncClient, headers: dict) -> dict:
    body = {
        "model": "auto",
        "stream": True,
        "max_tokens": 100,
        "messages": [{"role": "user", "content": question()}],
    }
    delays = []
    sent = time.time()
    result = {"ok": False, "started": sent}
    url = f"{GATEWAY}/v1/chat/completions"
    try:
        async with client.stream("POST", url, json=body, headers=headers) as response:
            timing = response.headers.get("server-timing", "")
            result["steps"] = {
                name: float(ms) for name, ms in (s.split(";dur=") for s in timing.split(", ") if s)
            }
            result["cache"] = response.headers.get("x-tomato-cache")
            if response.status_code != 200:
                result["error"] = f"{response.status_code} {(await response.aread())[:200]}"
                return result
            async for line in response.aiter_lines():
                now = time.time()
                if line == "data: [DONE]":
                    result["ok"] = True
                elif line.startswith("data: "):
                    choices = json.loads(line[6:]).get("choices")
                    times = ((choices[0]["delta"].get("content") if choices else "") or "").split()
                    if len(times) == 2:  # the first piece also says when the request arrived
                        result["before"] = (float(times[0]) - sent) * 1000
                        result["after"] = (now - float(times[1])) * 1000
                        result["held"] = (float(times[1]) - float(times[0])) * 1000
                        result["added"] = result["before"] + result["after"]
                    elif times:
                        delays.append((now - float(times[0])) * 1000)
    except httpx.HTTPError as exc:
        result["error"] = repr(exc)
    result["delays"] = delays
    return result


async def phase(client: httpx.AsyncClient, headers: dict, streams: int, seconds: float) -> list:
    results = []
    end = time.time() + seconds

    async def user() -> None:
        await asyncio.sleep(random.uniform(0, 2))  # people do not all start at the same moment
        while time.time() < end:
            results.append(await one_stream(client, headers))

    await asyncio.gather(*(user() for _ in range(streams)))
    return results


def line(name: str, values: list[float]) -> str:
    cuts = statistics.quantiles(values, n=100)
    return f"  {name:<34} p50 {cuts[49]:6.1f}   p95 {cuts[94]:6.1f}   p99 {cuts[98]:6.1f} ms"


def report(streams: int, seconds: float, results: list[dict]) -> None:
    good = [r for r in results if r["ok"] and "added" in r]
    hits = sum(r["ok"] for r in results) - len(good)  # a cached answer has no provider time
    errors = [r.get("error", "the stream ended early") for r in results if not r["ok"]]
    print(
        f"\n{streams} streams at once for {seconds:.0f} s: {len(good) + hits} good, {len(errors)} failed"
    )
    for error in sorted(set(errors))[:5]:
        print(f"  {errors.count(error)} x {error}")
    if len(good) < 2:
        return
    print(line("added before the first text", [r["added"] for r in good]))
    print(line("  on the way to the provider", [r["before"] for r in good]))
    print(line("  on the way back", [r["after"] for r in good]))
    print(line("added to each later piece", [d for r in good for d in r["delays"]]))
    slowest = sorted(good, key=lambda r: r["added"])[-max(1, len(good) // 20) :]
    for name, group in (("all", good), ("the slowest 5%", slowest)):
        # The fake provider's own 300 ms is taken off its step. "other" is time outside the steps,
        # such as waiting for the gateway to notice the request.
        steps = {
            step: statistics.mean(r["steps"].get(step, 0) for r in group)
            for step in good[0]["steps"]
        }
        added = statistics.mean(r["added"] for r in group)
        held = statistics.mean(r["held"] for r in group)
        steps["provider"] = steps.get("provider", 0) - held
        steps["other"] = added - sum(steps.values())
        print(f"  average for {name}: " + ", ".join(f"{k} {v:.1f}" for k, v in steps.items()))
    print(f"  cache hits, left out above: {hits}")


async def saved_requests(client: httpx.AsyncClient) -> int:
    headers = {"Authorization": f"Bearer {VIEWER_TOKEN}"}
    reply = await client.get(f"{GATEWAY}/api/admin/metrics?hours=1", headers=headers)
    return reply.raise_for_status().json()["total"]["requests"]


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--streams", type=int, default=50)
    parser.add_argument("--seconds", type=float, default=40)
    args = parser.parse_args()

    limits = httpx.Limits(max_connections=None, max_keepalive_connections=None)
    async with httpx.AsyncClient(timeout=30, limits=limits) as client:
        for _ in range(60):  # a new stack takes a few seconds to start
            try:
                await client.get(f"{GATEWAY}/healthz")
                break
            except httpx.TransportError:
                await asyncio.sleep(1)
        settings = {"rpm": 1_000_000, "budget_inr": 1_000_000}
        team = (await client.post(f"{GATEWAY}/api/eval/team", json=settings)).raise_for_status()
        headers = {"Authorization": f"Bearer {team.json()['api_key']}"}
        before = await saved_requests(client)

        sent = len(await phase(client, headers, args.streams, 3))  # warm up, not counted
        for streams, seconds in ((1, 10), (args.streams, args.seconds)):
            results = await phase(client, headers, streams, seconds)
            report(streams, seconds, results)
            sent += len(results)

        for _ in range(30):
            saved = await saved_requests(client) - before
            if saved >= sent:
                break
            await asyncio.sleep(1)
        print(f"\nTraces saved: {saved} of {sent}")


asyncio.run(main())
