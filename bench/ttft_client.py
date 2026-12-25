"""Open-loop streaming client: time to the first nonempty content token.

Requests start on a fixed schedule whatever the server does. Latency is timed from the
moment the request was *due*, so a late client or a slow server cannot hide a delay.
"""

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

import aiohttp
import uvloop


async def one(session: aiohttp.ClientSession, a: argparse.Namespace, i: int, due: float) -> dict[str, Any]:
    r: dict[str, Any] = {"i": i, "due": due, "start_lag": time.perf_counter() - due}
    body = {
        "model": a.model,
        "stream": True,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": f"Stream {i}: say something short."}],
    }
    chunks, done, buf = 0, False, b""
    try:
        async with session.post(f"{a.base_url}/v1/chat/completions", json=body) as resp:
            r["status"] = resp.status
            async for part in resp.content.iter_any():
                buf += part
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        done = True
                        continue
                    choices = json.loads(data).get("choices")
                    if choices and choices[0].get("delta", {}).get("content"):
                        chunks += 1
                        if chunks == 1:
                            r["ttft"] = time.perf_counter() - due
        r["total"] = time.perf_counter() - due
    except TimeoutError:
        r["error"] = "timeout"
    except Exception as e:  # any failure is data here, not a crash
        r["error"] = type(e).__name__
    r["chunks"] = chunks
    r["ok"] = done and r.get("status") == 200 and chunks > 0 and "error" not in r
    return r


async def run(a: argparse.Namespace) -> dict[str, Any]:
    timeout = aiohttp.ClientTimeout(total=30)
    headers = {"Authorization": f"Bearer {a.api_key}"}
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=0), timeout=timeout, headers=headers
    ) as session:
        t0 = time.perf_counter() + 0.5
        tasks = []
        for i in range(int(a.rate * (a.warmup + a.duration))):
            due = t0 + i / a.rate
            wait = due - time.perf_counter()
            if wait > 0:
                await asyncio.sleep(wait)
            tasks.append(asyncio.create_task(one(session, a, i, due)))
        results = await asyncio.gather(*tasks)
    measured = [r for r in results if r["due"] >= t0 + a.warmup]
    return {"offered": len(measured), "samples": measured}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--api-key", default="sk-none")
    ap.add_argument("--model", default="mock")
    ap.add_argument("--rate", type=float, required=True)
    ap.add_argument("--warmup", type=float, default=60)
    ap.add_argument("--duration", type=float, default=300)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    Path(a.out).write_text(json.dumps(uvloop.run(run(a))))


if __name__ == "__main__":
    main()
