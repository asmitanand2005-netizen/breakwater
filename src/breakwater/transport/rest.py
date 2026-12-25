"""REST in raw ASGI: parse, call the core, encode. No routing or provider logic here."""

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from breakwater.core.errors import GatewayError, bad_request
from breakwater.core.model import ChatRequest
from breakwater.core.pipeline import Call, Gateway

log = logging.getLogger("breakwater.rest")
tracer = trace.get_tracer("breakwater")

Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
Authenticate = Callable[[str], Awaitable[str]]

MAX_BODY = 20 * 2**20
PIECE = 64 * 1024
WRITE_SECONDS = 30.0  # a client that reads nothing for this long is treated as gone
JSON = (b"content-type", b"application/json")
SSE = [(b"content-type", b"text/event-stream; charset=utf-8"), (b"cache-control", b"no-cache")]

_encode = msgspec.json.Encoder().encode
_request = msgspec.json.Decoder(ChatRequest)


log = logging.getLogger("breakwater")
INTERNAL = GatewayError(500, "internal_error", "Something went wrong in the gateway")


class ClientGone(Exception):
    pass


async def read_body(receive: Receive, most: int | None = None) -> bytes:
    most = most or MAX_BODY
    parts, size = [], 0
    while True:
        m = await receive()
        if m["type"] == "http.disconnect":
            raise ClientGone
        parts.append(m.get("body", b""))
        size += len(parts[-1])
        if size > most:
            raise GatewayError(413, "request_too_large", f"The body may be at most {most} bytes")
        if not m.get("more_body"):
            return b"".join(parts)


def error_body(e: GatewayError) -> bytes:
    kind = "invalid_request_error" if e.status < 500 and e.status != 429 else "api_error"
    return _encode({"error": {"message": e.message, "type": kind, "code": e.code, "param": None}})


async def reply(send: Send, status: int, body: bytes, headers: list[tuple[bytes, bytes]]) -> None:
    length = (b"content-length", str(len(body)).encode())
    await send({"type": "http.response.start", "status": status, "headers": [JSON, length, *headers]})
    # In pieces, so that a client that does not read is noticed: a write waits only for the one before it.
    for at in range(0, len(body), PIECE):
        await _write(send, body[at : at + PIECE], more=True)
    await _write(send, b"", more=False)


async def _write(send: Send, body: bytes, more: bool) -> None:
    try:
        async with asyncio.timeout(WRITE_SECONDS):
            await send({"type": "http.response.body", "body": body, "more_body": more})
    except TimeoutError:
        raise ClientGone from None


async def send_error(send: Send, e: GatewayError, headers: list[tuple[bytes, bytes]]) -> None:
    if e.retry_after is not None:
        headers = [*headers, (b"retry-after", str(max(1, round(e.retry_after))).encode())]
    await reply(send, e.status, error_body(e), headers)


@contextlib.asynccontextmanager
async def cancel_on_disconnect(receive: Receive) -> Any:
    """Cancel the current task when the client goes away, which cancels the upstream call with it."""
    me = asyncio.current_task()
    assert me
    gone = False

    async def watch() -> None:
        nonlocal gone
        while (await receive())["type"] != "http.disconnect":
            pass
        gone = True
        me.cancel()

    watcher = asyncio.create_task(watch())
    try:
        yield
    except asyncio.CancelledError:
        if gone and me.uncancel() == 0:  # ours, not a server shutdown
            raise ClientGone from None
        raise
    finally:
        watcher.cancel()


class RestApp:
    def __init__(self, gateway: Gateway, authenticate: Authenticate) -> None:
        self._gw, self._authenticate = gateway, authenticate
        self._routes = {
            ("POST", "/v1/chat/completions"): self._chat,
            ("GET", "/v1/models"): self._models,
        }

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        method, path = scope["method"], scope["path"]
        if path == "/health":
            return await reply(send, 200, b'{"status":"ok"}', [])
        handler = self._routes.get((method, path))
        if handler is None:
            known = any(p == path for _, p in self._routes)
            e = GatewayError(405, "method_not_allowed", f"{method} is not supported here") if known else None
            return await send_error(send, e or GatewayError(404, "not_found", f"No such path: {path}"), [])
        started = time.perf_counter()
        headers = {k.decode("latin1"): v.decode("latin1") for k, v in scope["headers"]}
        request_id = secrets.token_hex(16)
        extra = [(b"x-request-id", request_id.encode())]
        parent = propagate.extract(headers) if "traceparent" in headers else None
        with tracer.start_as_current_span(f"{method} {path}", parent, SpanKind.SERVER) as span:
            if span.is_recording():
                span.set_attributes(
                    {
                        "http.request.method": method,
                        "http.route": path,
                        "breakwater.request_id": request_id,
                    }
                )
            try:
                with tracer.start_as_current_span("authentication"):
                    tenant = await self._authenticate(headers.get("authorization", ""))
                call = Call(request_id, tenant, span, started)
                await handler(call, receive, send, extra)
            except ClientGone:
                span.set_status(Status(StatusCode.ERROR, "client closed the connection"))
            except GatewayError as e:
                span.set_attribute("http.response.status_code", e.status)
                span.set_attribute("error.type", e.code)
                if e.status >= 500:
                    span.set_status(Status(StatusCode.ERROR, e.message))
                await send_error(send, e, extra)
            except Exception:  # a bug of ours: still answer in the API's own format
                log.exception("request %s failed", request_id)
                span.set_status(Status(StatusCode.ERROR, "internal error"))
                await send_error(send, INTERNAL, extra)

    async def _models(self, call: Call, receive: Receive, send: Send, extra: list[Any]) -> None:
        data = [
            {"id": name, "object": "model", "created": created, "owned_by": "breakwater"}
            for name, created in self._gw.list_models()
        ]
        await reply(send, 200, _encode({"object": "list", "data": data}), extra)

    async def _chat(self, call: Call, receive: Receive, send: Send, extra: list[Any]) -> None:
        raw = await read_body(receive)
        try:
            req = _request.decode(raw)
        except msgspec.ValidationError as e:
            raise bad_request(str(e)) from e
        except (msgspec.DecodeError, UnicodeDecodeError) as e:
            raise bad_request(f"The body is not valid JSON: {e}") from e
        except RecursionError as e:
            raise bad_request("The body is nested too deeply") from e
        async with cancel_on_disconnect(receive):
            if not req.stream:
                body = _encode(await self._gw.complete(req, call))
                return await reply(send, 200, body, extra)
            await self._stream(req, call, send, extra)

    async def _stream(self, req: ChatRequest, call: Call, send: Send, extra: list[Any]) -> None:
        stream = await self._gw.stream(req, call)
        try:
            await send({"type": "http.response.start", "status": 200, "headers": [*SSE, *extra]})
            try:
                async for chunk in stream:
                    event = b"data: " + _encode(chunk) + b"\n\n"
                    await _write(send, event, more=True)
                last = b"data: [DONE]\n\n"
            except GatewayError as e:
                # The client already holds half an answer, so this cannot be retried or hidden.
                # Say so in the stream and do not send [DONE].
                last = b"data: " + error_body(e) + b"\n\n"
            except ClientGone:
                raise
            except Exception:
                log.exception("request %s failed mid-stream", call.request_id)
                last = b"data: " + error_body(INTERNAL) + b"\n\n"
            await _write(send, last, more=False)
        finally:
            await stream.close()
