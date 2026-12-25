"""Provider contract, and the adapter for anything that speaks the OpenAI chat format."""

import asyncio
import email.utils
import json
import math
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any, ClassVar, Protocol

import aiohttp
import msgspec

from breakwater.core.errors import Kind, UpstreamError
from breakwater.core.model import ChatChunk, ChatCompletion, ChatRequest, StreamOptions

MAX_REPLY = 32 * 2**20
MAX_EVENT = 4 * 2**20
MAX_RETRY_AFTER = 3600.0  # longer or nonsensical hints must not switch a provider off for good


class Provider(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def otel_name(self) -> str: ...
    @property
    def supports(self) -> frozenset[str]: ...

    async def complete(self, req: ChatRequest, model: str) -> ChatCompletion: ...

    def stream(self, req: ChatRequest, model: str) -> AsyncGenerator[ChatChunk]:
        """Raises UpstreamError for anything that goes wrong, including a stream that just stops."""
        ...

    async def close(self) -> None: ...


def retry_after_seconds(value: str | None) -> float | None:
    """Retry-After is either seconds or an HTTP date."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return None
    return min(max(0.0, seconds), MAX_RETRY_AFTER) if math.isfinite(seconds) else None


def error_message(body: bytes) -> str:
    try:
        d = json.loads(body)
        err = d[0]["error"] if isinstance(d, list) else d["error"]
        return str(err["message"] if isinstance(err, dict) else err)[:500]
    except (ValueError, KeyError, TypeError, IndexError):
        return "no usable error message from the provider"


def classify(status: int, retry_after: float | None, message: str, provider: str) -> UpstreamError:
    # Provider texts are passed on only for a bad request. Others can name our account there.
    if status == 429:
        return UpstreamError(
            Kind.RATE_LIMITED, f"{provider} is rate limiting", status=429,
            code="rate_limit_exceeded", retry_after=retry_after, upstream_status=status,
        )  # fmt: skip
    if status in (401, 402, 403, 404):
        # Our credentials, credit or model name. The caller did nothing wrong, so do not echo a 401.
        return UpstreamError(Kind.FATAL, f"{provider} refused the gateway ({status})", upstream_status=status)
    if status in (400, 413, 422):
        return UpstreamError(
            Kind.CLIENT_ERROR, message, status=status, code="invalid_request_error", upstream_status=status
        )
    kind = Kind.RETRYABLE if status >= 500 or status in (408, 409, 425) else Kind.FATAL
    return UpstreamError(
        kind, f"{provider} failed with {status}", retry_after=retry_after, upstream_status=status
    )


class HTTPProvider:
    """Connection pool, timeouts and error mapping shared by all HTTP adapters."""

    otel_name: ClassVar[str] = "openai"
    supports: ClassVar[frozenset[str]] = frozenset()
    name: str

    def __init__(
        self, name: str, base_url: str, api_key: str, *, first_byte_timeout: float = 30,
        answer_timeout: float = 120, idle_timeout: float = 30,
    ) -> None:  # fmt: skip
        self.name, self.base_url = name, base_url.rstrip("/")
        self._api_key = api_key
        self._first_byte, self._answer, self._idle = first_byte_timeout, answer_timeout, idle_timeout
        self._session: aiohttp.ClientSession | None = None

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:  # needs a running loop, so not in __init__
            self._session = aiohttp.ClientSession(
                # No limit here: waiting for a free connection would look like a slow provider. The
                # limit on open requests per tenant is in the pipeline.
                connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=300, keepalive_timeout=60),
                headers={**self._headers(), "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),  # the rest is timed below
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self._session

    async def complete(self, req: ChatRequest, model: str) -> ChatCompletion:
        raise NotImplementedError

    def stream(self, req: ChatRequest, model: str) -> AsyncGenerator[ChatChunk]:
        raise NotImplementedError

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    def _broken(self, e: BaseException) -> UpstreamError:
        if isinstance(e, TimeoutError):
            return UpstreamError(
                Kind.RETRYABLE, f"{self.name} timed out", status=504, code="upstream_timeout"
            )
        return UpstreamError(Kind.RETRYABLE, f"connection to {self.name} failed ({type(e).__name__})")

    async def _open(self, url: str, body: bytes) -> aiohttp.ClientResponse:
        resp = await self._get_session().post(url, data=body, allow_redirects=False)
        if resp.status == 200:
            return resp
        async with resp:
            raw = await resp.content.read(65536)
        if resp.status == 400 and b"API_KEY_INVALID" in raw:  # Gemini's way of saying 401
            raise classify(401, None, "", self.name)
        wait = retry_after_seconds(resp.headers.get("Retry-After"))
        raise classify(resp.status, wait, error_message(raw), self.name)

    async def _post(self, url: str, body: bytes) -> bytes:
        try:
            async with asyncio.timeout(self._answer) as limit, await self._open(url, body) as resp:
                parts, size = [], 0
                async for part in resp.content.iter_any():
                    parts.append(part)
                    size += len(part)
                    if size > MAX_REPLY:
                        raise UpstreamError(Kind.RETRYABLE, f"{self.name} sent more than {MAX_REPLY} bytes")
                return b"".join(parts)
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            error = self._broken(e)
            error.slow_answer = limit.expired()
            raise error from e

    async def _events(self, url: str, body: bytes) -> AsyncGenerator[bytes]:
        """The data of each server-sent event. Comments and other fields are skipped."""
        try:
            started = asyncio.get_running_loop().time()
            async with asyncio.timeout(self._first_byte):
                resp = await self._open(url, body)
            async with resp, aclosing(sse_data(resp.content.iter_any())) as it:
                # From the request to the first event, whatever headers or comment lines come before it.
                until = started + self._first_byte
                while True:
                    async with asyncio.timeout_at(until):
                        data = await anext(it, None)
                    until = asyncio.get_running_loop().time() + self._idle
                    if data is None:
                        return
                    yield data
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            raise self._broken(e) from e


async def sse_data(parts: AsyncIterator[bytes]) -> AsyncGenerator[bytes]:
    """Works on whole lines, so a JSON value or UTF-8 character split across reads is safe.

    Every provider here sends one data line per event, so lines are not joined.
    """
    rest = b""
    async for part in parts:
        *lines, rest = (rest + part).split(b"\n")
        if len(rest) > MAX_EVENT:
            raise UpstreamError(Kind.RETRYABLE, f"the provider sent a line of more than {MAX_EVENT} bytes")
        for line in lines:
            if line.startswith(b"data:"):
                yield line[5:].strip()


class _StreamError(msgspec.Struct):
    error: Any = None


class OpenAICompatible(HTTPProvider):
    supports = frozenset({"tools", "vision", "remote_image", "json_object", "json_schema", "penalties",
                          "single_tool_call", "strict_tools"})  # fmt: skip

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._encode = msgspec.json.Encoder().encode
        self._reply = msgspec.json.Decoder(ChatCompletion)
        self._chunk = msgspec.json.Decoder(ChatChunk)
        self._url = f"{self.base_url}/chat/completions"

    def adapt(self, req: ChatRequest) -> ChatRequest:
        """Hook for provider quirks. Must not change req in place: a retry may go elsewhere."""
        return req

    def _body(self, req: ChatRequest, model: str, stream: bool) -> bytes:
        out = msgspec.structs.replace(
            self.adapt(req), model=model, stream=stream,
            stream_options=StreamOptions(include_usage=True) if stream else None,
        )  # fmt: skip
        return self._encode(out)

    async def complete(self, req: ChatRequest, model: str) -> ChatCompletion:
        raw = await self._post(self._url, self._body(req, model, False))
        try:
            return self._reply.decode(raw)
        except msgspec.DecodeError as e:
            raise UpstreamError(Kind.RETRYABLE, f"{self.name} sent an unreadable reply") from e

    async def stream(self, req: ChatRequest, model: str) -> AsyncGenerator[ChatChunk]:
        finished = False
        # aclosing: when our caller goes away, the upstream connection must close now, not at GC time
        async with aclosing(self._events(self._url, self._body(req, model, True))) as events:
            async for data in events:
                if data == b"[DONE]":
                    return
                try:
                    chunk = self._chunk.decode(data)
                except msgspec.DecodeError as e:
                    raise self._in_stream_error(data) from e
                if b'"error"' in data and (err := msgspec.json.decode(data, type=_StreamError).error):
                    raise self._mid_stream(err)
                finished = finished or any(c.finish_reason for c in chunk.choices)
                yield chunk
        if not finished:
            raise UpstreamError(Kind.RETRYABLE, f"{self.name} ended the stream early")

    def _in_stream_error(self, data: bytes) -> UpstreamError:
        try:
            err = msgspec.json.decode(data, type=_StreamError).error
        except msgspec.DecodeError:
            err = None
        return self._mid_stream(err)

    def _mid_stream(self, err: Any) -> UpstreamError:
        detail = err.get("message", err) if isinstance(err, dict) else err
        return UpstreamError(Kind.RETRYABLE, f"{self.name} failed mid-stream: {str(detail)[:300]}")
