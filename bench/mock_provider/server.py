"""OpenAI-compatible mock provider with scriptable faults.

Several fake providers live in one process, separated by path prefix: /p/<provider>/v1/...
A bare /v1/... is provider "default". Behaviour is chosen, in order of precedence, by
  1. a model name such as "mock-500" (stateless, so it works with several workers)
  2. the provider's scenario set through POST /_mock/scenario (single worker only)
  3. the defaults: 200 ms to first byte, 37 content chunks, 15 ms apart
"""

import argparse
import asyncio
import json
import multiprocessing
import random
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass, replace
from typing import Any

import uvloop
from aiohttp import web

FAULTS = ("429", "500", "400", "401", "hang", "drop", "hang_mid")


@dataclass(frozen=True)
class Scenario:
    fault: str = "ok"  # ok | 429 | 500 | 400 | 401 | hang | drop | hang_mid
    fault_rate: float = 1.0  # share of requests that get the fault
    delay_ms: float = 200
    chunks: int = 37
    chunk_ms: float = 15
    retry_after: str | None = "1"
    fault_after: int = 5  # chunks sent before drop / hang_mid
    error_delay_ms: float = 0  # wait before a 4xx or 5xx, for a provider that fails slowly
    tool_call: bool = False

    def __post_init__(self) -> None:
        if self.fault != "ok" and self.fault not in FAULTS:
            raise ValueError(f"unknown fault {self.fault!r}")


MODEL_SCENARIOS: dict[str, Scenario] = {
    **{f"mock-{f}": Scenario(fault=f) for f in FAULTS},
    "mock-fast": Scenario(delay_ms=0, chunk_ms=0),
    "mock-tool": Scenario(delay_ms=0, chunk_ms=0, tool_call=True),
}
ERRORS = {
    "429": ("rate_limit_exceeded", "Rate limit reached"),
    "500": ("server_error", "The server had an error"),
    "400": ("invalid_request_error", "Invalid request"),
    "401": ("invalid_api_key", "Incorrect API key"),
}
WORDS = "the quick brown fox jumps over a lazy dog while seven grey boats wait".split()


class State:
    def __init__(self) -> None:
        self.scenarios: dict[str, Scenario] = {}
        self.reset()

    def reset(self) -> None:
        self.counts: Counter[str] = Counter()
        self.recent: deque[dict[str, Any]] = deque(maxlen=2000)


STATE = web.AppKey("state", State)


def pick(state: State, provider: str, model: str) -> Scenario:
    sc = MODEL_SCENARIOS.get(model) or state.scenarios.get(provider) or Scenario()
    if sc.fault != "ok" and sc.fault_rate < 1 and random.random() >= sc.fault_rate:
        sc = replace(sc, fault="ok")
    return sc


def content(n: int) -> list[str]:
    return [WORDS[i % len(WORDS)] + " " for i in range(n)]


TOOL_CALL = {
    "id": "call_mock1",
    "type": "function",
    "function": {"name": "get_weather", "arguments": '{"city":"Pune"}'},
}


async def chat(request: web.Request) -> web.StreamResponse:
    state = request.app[STATE]
    provider = request.match_info.get("provider", "default")
    body = await request.json()
    model = body.get("model", "mock")
    sc = pick(state, provider, model)
    rec: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "stream": bool(body.get("stream")),
        "start": time.time(),
        "outcome": "running",
        "chunks": 0,
        "auth": request.headers.get("Authorization", "")[:24],
        "traceparent": request.headers.get("traceparent"),
        "body": body,
    }
    state.recent.append(rec)
    state.counts[f"{provider}.started"] += 1
    try:
        resp = await respond(request, body, model, sc, rec)
        rec["outcome"] = sc.fault
        return resp
    except (asyncio.CancelledError, ConnectionResetError):
        rec["outcome"] = "client_closed"
        raise
    finally:
        rec["end"] = time.time()
        state.counts[f"{provider}.{rec['outcome']}"] += 1


async def respond(
    request: web.Request, body: dict[str, Any], model: str, sc: Scenario, rec: dict[str, Any]
) -> web.StreamResponse:
    if sc.fault == "hang" or (sc.fault == "hang_mid" and not body.get("stream")):
        await asyncio.sleep(3600)
    if sc.fault in ERRORS:
        if sc.error_delay_ms:
            await asyncio.sleep(sc.error_delay_ms / 1000)
        code, message = ERRORS[sc.fault]
        headers = {"Retry-After": sc.retry_after} if sc.fault == "429" and sc.retry_after else {}
        err = {"error": {"message": message, "type": code, "code": code, "param": None}}
        return web.json_response(err, status=int(sc.fault), headers=headers)
    if sc.delay_ms:
        await asyncio.sleep(sc.delay_ms / 1000)
    rid, created = f"chatcmpl-mock{random.getrandbits(48):x}", int(time.time())
    words = content(sc.chunks)
    usage = {
        "prompt_tokens": sum(len(str(m.get("content") or "").split()) for m in body.get("messages", [])),
        "completion_tokens": len(words),
    }
    usage["total_tokens"] = sum(usage.values())
    finish = "tool_calls" if sc.tool_call else "stop"

    if not body.get("stream"):
        if sc.fault == "drop":
            assert request.transport is not None
            request.transport.abort()
            return web.Response()  # never sent: the connection is already gone
        msg: dict[str, Any] = {"role": "assistant", "content": "".join(words)}
        if sc.tool_call:
            msg = {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]}
        return web.json_response(
            {
                "id": rid,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish, "logprobs": None}],
                "usage": usage,
            }
        )

    head = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model}

    def event(delta: dict[str, Any], fin: str | None = None) -> bytes:
        d = {**head, "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}
        return b"data: " + json.dumps(d, separators=(",", ":")).encode() + b"\n\n"

    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    await resp.write(event({"role": "assistant", "content": ""}))
    if sc.tool_call:
        fn = TOOL_CALL["function"]
        assert isinstance(fn, dict)
        first = {**TOOL_CALL, "index": 0, "function": {"name": fn["name"], "arguments": ""}}
        await resp.write(event({"tool_calls": [first]}))
        for part in ('{"city":', '"Pune"}'):
            await resp.write(event({"tool_calls": [{"index": 0, "function": {"arguments": part}}]}))
    else:
        for i, w in enumerate(words):
            if i:
                await asyncio.sleep(sc.chunk_ms / 1000)
            if i == sc.fault_after and sc.fault == "drop":
                assert request.transport is not None
                request.transport.abort()
                return resp
            if i == sc.fault_after and sc.fault == "hang_mid":
                await asyncio.sleep(3600)
            await resp.write(event({"content": w}))
            rec["chunks"] = i + 1
    await resp.write(event({}, finish))
    if (body.get("stream_options") or {}).get("include_usage"):
        await resp.write(b"data: " + json.dumps({**head, "choices": [], "usage": usage}).encode() + b"\n\n")
    await resp.write(b"data: [DONE]\n\n")
    await resp.write_eof()
    return resp


async def gemini(request: web.Request) -> web.StreamResponse:
    """Just enough of Gemini's native API to exercise the adapter, with the same faults."""
    state = request.app[STATE]
    provider, model, method = (request.match_info[k] for k in ("provider", "model", "method"))
    body = await request.json()
    sc = pick(state, provider, model)
    stream = method == "streamGenerateContent"
    rec: dict[str, Any] = {
        "provider": provider, "model": model, "stream": stream, "start": time.time(), "outcome": "running",
        "auth": request.headers.get("x-goog-api-key", "")[:24], "body": body,
    }  # fmt: skip
    state.recent.append(rec)
    state.counts[f"{provider}.started"] += 1
    words = content(sc.chunks)
    text = " ".join(p.get("text", "") for c in body["contents"] for p in c["parts"])
    counts = {"promptTokenCount": len(text.split()), "candidatesTokenCount": len(words)}
    counts["totalTokenCount"] = sum(counts.values())

    def event(parts: list[dict[str, Any]], finish: str | None = None) -> dict[str, Any]:
        cand: dict[str, Any] = {"content": {"role": "model", "parts": parts}, "index": 0}
        if finish:
            cand["finishReason"] = finish
        return {"candidates": [cand], "usageMetadata": counts, "modelVersion": model, "responseId": "mock"}

    call: dict[str, Any] = {
        "functionCall": {"name": "get_weather", "args": {"city": "Pune"}},
        "thoughtSignature": "c2ln",
    }
    try:
        if sc.fault in ("hang", "hang_mid"):
            await asyncio.sleep(3600)
        if sc.fault in ERRORS:
            err = {"error": {"code": int(sc.fault), "message": ERRORS[sc.fault][1], "status": "MOCK"}}
            rec["outcome"] = sc.fault
            return web.json_response(err, status=int(sc.fault))
        await asyncio.sleep(sc.delay_ms / 1000)
        rec["outcome"] = sc.fault
        if not stream:
            return web.json_response(event([call] if sc.tool_call else [{"text": "".join(words)}], "STOP"))
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        parts = [call] if sc.tool_call else [{"text": w} for w in words]
        for i, part in enumerate(parts):
            if i == sc.fault_after and sc.fault == "drop":
                assert request.transport is not None
                request.transport.abort()
                return resp
            data = json.dumps(event([part], "STOP" if i == len(parts) - 1 else None))
            await resp.write(b"data: " + data.encode() + b"\r\n\r\n")
            await asyncio.sleep(sc.chunk_ms / 1000)
        await resp.write_eof()
        return resp
    except (asyncio.CancelledError, ConnectionResetError):
        rec["outcome"] = "client_closed"
        raise
    finally:
        rec["end"] = time.time()
        state.counts[f"{provider}.{rec['outcome']}"] += 1


async def models(request: web.Request) -> web.Response:
    ids = ["mock", *MODEL_SCENARIOS]
    data = [{"id": i, "object": "model", "created": 0, "owned_by": "mock"} for i in ids]
    return web.json_response({"object": "list", "data": data})


async def set_scenario(request: web.Request) -> web.Response:
    """Body: {"provider": "a", "fault": "500", ...}. A body with only a provider clears it."""
    body = await request.json()
    provider = body.pop("provider", "default")
    if body:
        try:
            request.app[STATE].scenarios[provider] = Scenario(**body)
        except (TypeError, ValueError) as e:
            return web.json_response({"error": str(e)}, status=400)
    else:
        request.app[STATE].scenarios.pop(provider, None)
    return web.json_response({k: asdict(v) for k, v in request.app[STATE].scenarios.items()})


async def stats(request: web.Request) -> web.Response:
    s = request.app[STATE]
    return web.json_response({"counts": dict(s.counts), "recent": list(s.recent)})


async def reset(request: web.Request) -> web.Response:
    request.app[STATE].scenarios.clear()
    request.app[STATE].reset()
    return web.json_response({})


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def make_app() -> web.Application:
    app = web.Application(client_max_size=64 * 2**20)
    app[STATE] = State()
    for prefix in ("", "/p/{provider}"):
        app.router.add_post(prefix + "/v1/chat/completions", chat)
        app.router.add_get(prefix + "/v1/models", models)
    app.router.add_post("/p/{provider}/v1beta/models/{model}:{method}", gemini)
    app.router.add_post("/_mock/scenario", set_scenario)
    app.router.add_get("/_mock/stats", stats)
    app.router.add_post("/_mock/reset", reset)
    app.router.add_get("/health", health)
    return app


def serve(host: str, port: int) -> None:
    # handler_cancellation: a client disconnect cancels the handler, which is how we observe it
    uvloop.install()
    web.run_app(
        make_app(),
        host=host,
        port=port,
        reuse_port=True,
        access_log=None,
        handler_cancellation=True,
        print=lambda *_: None,
        loop=uvloop.new_event_loop(),
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--workers", type=int, default=1)
    a = ap.parse_args()
    procs = [multiprocessing.Process(target=serve, args=(a.host, a.port)) for _ in range(a.workers - 1)]
    for p in procs:
        p.start()
    try:
        serve(a.host, a.port)
    finally:
        for p in procs:
            p.terminate()


if __name__ == "__main__":
    main()
