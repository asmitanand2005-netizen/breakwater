"""The one path every chat request takes, whichever transport it came in on."""

import asyncio
import contextlib
import math
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from msgspec import UNSET
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from breakwater.core.errors import GatewayError, Kind, UpstreamError, bad_request
from breakwater.core.model import (
    ChatChunk,
    ChatCompletion,
    ChatRequest,
    Usage,
    estimate_input_tokens,
    features_needed,
)  # fmt: skip
from breakwater.routing import retry
from breakwater.routing.breaker import Permit
from breakwater.routing.scorer import Deployment, choose
from breakwater.telemetry.usage import UsageRow

tracer = trace.get_tracer("breakwater")

GAVE_UP_AFTER = 1.0  # seconds of silence; leaving sooner says nothing about the provider
AVOID_SECONDS = 30.0  # the same time an open breaker would skip it
MAX_AVOIDED = 10_000


@dataclass(slots=True)
class Call:
    """One request's bookkeeping. The transport creates it, the pipeline fills it in."""

    request_id: str
    tenant: str
    span: Any  # the request's root span
    started: float = field(default_factory=time.perf_counter)
    upstream_s: float = 0.0  # time spent waiting on providers, including failed tries and backoff
    deployment: Deployment | None = None
    left_waiting: bool = False  # the caller went away while a provider was working on it
    counted: bool = False  # among its tenant's open requests, until finish()


class ChatStream:
    """Chunks of one answer. The first chunk has already arrived, so failover is over.

    Always call close(), even if never iterated: it cancels the upstream call and does the accounting.
    """

    def __init__(
        self, gateway: "Gateway", call: Call, req: ChatRequest, dep: Deployment, permit: Permit,
        first: ChatChunk, rest: AsyncGenerator[ChatChunk], opened: float, span: Any,
    ) -> None:  # fmt: skip
        self._gw, self._call, self._req, self._dep, self._permit = gateway, call, req, dep, permit
        self._next: ChatChunk | None = first
        self._rest, self._opened, self._attempt_span = rest, opened, span
        self._span = tracer.start_span("streaming", trace.set_span_in_context(call.span))
        self._usage: Usage | None = None
        self._status = "client_closed"  # unless we learn otherwise
        self._saw_content = False
        self._received = 0  # characters, to estimate the cost of a stream that ends early
        self._asked: float | None = None  # when we began to wait for the chunk we have not got yet
        self._closed = False

    def __aiter__(self) -> "ChatStream":
        return self

    async def __anext__(self) -> ChatChunk:
        while True:
            if self._next is not None:
                chunk, self._next = self._next, None
            else:
                self._asked = time.perf_counter()
                try:
                    chunk = await anext(self._rest)
                    self._asked = None
                except StopAsyncIteration:
                    self._status, self._asked = "ok", None
                    self._permit.ok()
                    self._gw.answered(self._call.tenant, self._dep)
                    raise
                except UpstreamError as e:
                    self._status, self._asked = "interrupted", None
                    self._permit.fail()
                    self._span.set_status(Status(StatusCode.ERROR, e.message))
                    raise
            if not self._saw_content and any(c.delta.content or c.delta.tool_calls for c in chunk.choices):
                self._saw_content = True
                ttft = time.perf_counter() - self._opened
                self._dep.health.ttft.add(ttft)
                self._attempt_span.set_attribute("gen_ai.response.time_to_first_chunk", ttft)
            for c in chunk.choices:
                self._received += len(c.delta.content or "")
                for t in c.delta.tool_calls or ():
                    self._received += len((t.function and t.function.arguments) or "")
            if chunk.usage:
                self._usage = chunk.usage
                if not self._req.wants_usage:
                    if not chunk.choices:
                        continue  # we asked for this chunk, the caller did not
                    chunk.usage = UNSET
            chunk.model = self._req.model
            return chunk

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._rest.aclose()
        finally:
            self._permit.release()
            if self._asked is not None:
                self._gw.note_given_up(self._call.tenant, self._dep, time.perf_counter() - self._asked)
            usage = self._usage or Usage(
                prompt_tokens=estimate_input_tokens(self._req), completion_tokens=self._received // 4 + 1
            )
            self._gw.finish(
                self._call, self._dep, self._req, usage, self._status, stream=True,
                estimated=self._usage is None,
            )  # fmt: skip
            _describe_usage(self._attempt_span, self._usage)
            self._attempt_span.end()
            self._span.end()


def _describe_usage(span: Any, usage: Usage | None) -> None:
    if usage:
        span.set_attribute("gen_ai.usage.input_tokens", usage.prompt_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", usage.completion_tokens)


class Gateway:
    def __init__(
        self, models: dict[str, list[Deployment]], cost_weight: float, record: Callable[[UsageRow], None],
        tenant_concurrency: int = 500,
    ) -> None:  # fmt: skip
        self._limit = tenant_concurrency
        self._open: dict[str, int] = {}  # requests under way per tenant
        self.models = models
        self._weight = cost_weight
        self._record = record
        self._budget = retry.RetryBudget()
        self._avoid: dict[tuple[str, str], float] = {}  # (tenant, deployment): until when
        self._created = int(time.time())

    def list_models(self) -> list[tuple[str, int]]:
        return [(name, self._created) for name in sorted(self.models)]

    async def close(self) -> None:
        for provider in {id(d.provider): d.provider for ds in self.models.values() for d in ds}.values():
            await provider.close()

    async def complete(self, req: ChatRequest, call: Call) -> ChatCompletion:
        async def once(dep: Deployment, permit: Permit, span: Any) -> ChatCompletion:
            reply = await dep.provider.complete(req, dep.model)
            permit.ok()
            self.answered(call.tenant, dep)
            _describe_usage(span, reply.usage)
            span.end()
            return reply

        reply = await self._with_failover(req, call, once)
        assert call.deployment
        usage = reply.usage
        if usage is None:
            text = sum(
                len(c.message.content or "")
                + sum(len(t.function.arguments or "") for t in c.message.tool_calls or ())
                for c in reply.choices
            )
            usage = Usage(prompt_tokens=estimate_input_tokens(req), completion_tokens=text // 4 + 1)
        self.finish(call, call.deployment, req, usage, "ok", stream=False, estimated=reply.usage is None)
        reply.model = req.model
        return reply

    async def stream(self, req: ChatRequest, call: Call) -> ChatStream:
        """Returns once the first chunk is here. Until then failures can still move to another provider."""

        async def once(dep: Deployment, permit: Permit, span: Any) -> ChatStream:
            opened = time.perf_counter()
            chunks = dep.provider.stream(req, dep.model)
            try:
                first = await anext(chunks, None)
                if first is None:
                    raise UpstreamError(Kind.RETRYABLE, f"{dep.provider.name} sent an empty stream")
                permit.started()
                dep.health.answered()
            except BaseException:
                await chunks.aclose()
                raise
            return ChatStream(self, call, req, dep, permit, first, chunks, opened, span)

        return await self._with_failover(req, call, once)

    def answered(self, tenant: str, dep: Deployment) -> None:
        dep.health.answered()
        self._avoid.pop((tenant, dep.name), None)

    async def _with_failover[T](
        self, req: ChatRequest, call: Call, once: Callable[[Deployment, Permit, Any], Awaitable[T]]
    ) -> T:
        try:
            if self._open.get(call.tenant, 0) >= self._limit:
                message = f"You already have {self._limit} requests open here"
                raise GatewayError(429, "too_many_open_requests", message, 1)
            self._open[call.tenant] = self._open.get(call.tenant, 0) + 1
            call.counted = True
            return await self._attempts(req, call, once)
        except asyncio.CancelledError:
            # The provider had the prompt and may bill for it. What it had written by then is unknown.
            seen = Usage(prompt_tokens=estimate_input_tokens(req)) if call.left_waiting else None
            self.finish(
                call,
                call.deployment,
                req,
                seen,
                "client_closed",
                bool(req.stream),
                estimated=seen is not None,
            )
            raise
        except GatewayError as e:
            late = Usage(prompt_tokens=estimate_input_tokens(req)) if e.code == "upstream_timeout" else None
            self.finish(
                call, call.deployment, req, late, e.code, bool(req.stream), estimated=late is not None
            )
            raise
        except Exception:
            self.finish(call, call.deployment, req, None, "internal_error", bool(req.stream))
            raise

    async def _attempts[T](
        self, req: ChatRequest, call: Call, once: Callable[[Deployment, Permit, Any], Awaitable[T]]
    ) -> T:
        deployments = self.models.get(req.model)
        if not deployments:
            raise GatewayError(404, "model_not_found", f"The model {req.model!r} does not exist")
        if not req.messages:
            raise bad_request("messages must not be empty")
        needs = features_needed(req)
        if not any(needs <= d.features for d in deployments):
            raise bad_request(f"no provider of {req.model!r} supports: {', '.join(sorted(needs))}")
        tokens_in = estimate_input_tokens(req)
        root = trace.set_span_in_context(call.span)
        self._budget.earn()
        # Skipped while there is another provider to try.
        tried = self._avoided(call.tenant, deployments)
        broken: set[str] = set()  # fatal there: never again for this request
        attempted: set[str] = set()
        last: UpstreamError | None = None
        for attempt in range(retry.MAX_ATTEMPTS):
            with tracer.start_as_current_span("routing", root) as span:
                now = time.monotonic()
                pick = lambda skip, last_resort=False: choose(  # noqa: E731
                    deployments, needs, tokens_in, req.output_limit, self._weight, now, skip, last_resort  # noqa: B023
                )  # fmt: skip
                # Best: neither avoided nor tried. Then avoided ones, then those that just failed.
                dep = pick(tried | broken) or pick(attempted | broken) or pick(broken) or pick(broken, True)
                span.set_attribute("breakwater.attempt", attempt + 1)
                if dep:
                    span.set_attribute("breakwater.deployment", dep.name)
            if dep is None:
                raise last or self._none_usable(deployments, needs)
            # The provider that refused did no work, so the first try at another one is not extra load.
            refused = last and last.kind in (Kind.RATE_LIMITED, Kind.FATAL)
            moved = refused and dep.name not in attempted
            if last and not moved and not self._budget.spend():
                raise last
            attempted.add(dep.name)
            self._look_again(call.tenant, dep)
            call.deployment = dep
            permit = dep.health.breaker.acquire()
            dep.health.quota.take()
            began = time.perf_counter()
            span = tracer.start_span(f"chat {dep.model}", root, SpanKind.CLIENT)
            if span.is_recording():
                span.set_attributes(
                    {
                        "gen_ai.operation.name": "chat",
                        "gen_ai.provider.name": dep.provider.otel_name,
                        "gen_ai.request.model": dep.model,
                        "gen_ai.request.stream": bool(req.stream),
                        "breakwater.provider": dep.provider.name,
                    }
                )
            try:
                return await once(dep, permit, span)
            except UpstreamError as e:
                last = e
                wait = self._after_failure(e, call.tenant, dep, permit, attempt)
                span.set_status(Status(StatusCode.ERROR, e.message))
                span.set_attribute("error.type", str(e.upstream_status or e.code))
                span.end()
                if wait is None:
                    raise
                (broken if e.kind is Kind.FATAL else tried).add(dep.name)
                if attempt + 1 == retry.MAX_ATTEMPTS:
                    raise
                # A rate limit is that provider's problem: only wait it out if there is nowhere else to go.
                if e.kind is Kind.RATE_LIMITED and pick(attempted | broken) is None:
                    if wait > retry.MAX_WAIT_FOR_RETRY_AFTER:
                        raise
                    await asyncio.sleep(wait + 0.002)  # uvloop rounds to milliseconds, sometimes down
                else:
                    await asyncio.sleep(retry.backoff(attempt))
            except BaseException:
                call.left_waiting = True
                permit.release()
                self.note_given_up(call.tenant, dep, time.perf_counter() - began)
                span.set_status(Status(StatusCode.ERROR, "cancelled"))
                span.end()
                raise
            finally:
                call.upstream_s += time.perf_counter() - began
        assert last
        raise last

    def note_given_up(self, tenant: str, dep: Deployment, waited: float) -> None:
        """The caller left while waiting for the first byte or the next one.

        Its next requests try the other providers first. Only this tenant's: callers decide when to leave,
        so counting it against the provider's health would let one of them switch it off for everybody.
        """
        if waited >= GAVE_UP_AFTER:
            self._avoid_for(tenant, dep)

    def _avoid_for(self, tenant: str, dep: Deployment) -> None:
        if len(self._avoid) >= MAX_AVOIDED:
            self._avoid.clear()
        self._avoid[tenant, dep.name] = time.monotonic() + AVOID_SECONDS

    def _avoided(self, tenant: str, deployments: list[Deployment]) -> set[str]:
        now = time.monotonic()
        return {
            d.name for d in deployments
            if d.health.avoid_until > now or self._avoid.get((tenant, d.name), 0) > now
        }  # fmt: skip

    def _look_again(self, tenant: str, dep: Deployment) -> None:
        """The first request to go back after the pause finds out for the tenant; the others wait."""
        if self._avoid.get((tenant, dep.name), math.inf) <= time.monotonic():
            self._avoid_for(tenant, dep)

    def _after_failure(
        self, e: UpstreamError, tenant: str, dep: Deployment, permit: Permit, attempt: int
    ) -> float | None:
        """Update that deployment's health. Returns how long it asked us to wait, None for "do not retry"."""
        if e.kind is Kind.CLIENT_ERROR:
            permit.release()
            return None
        if e.kind is Kind.RATE_LIMITED:
            permit.release()
            wait = e.retry_after if e.retry_after is not None else retry.BASE_DELAY * 2**attempt
            dep.health.rate_limited(time.monotonic(), wait)
            return wait
        if e.only_this_tenant:
            permit.suspect(tenant)
            self._avoid_for(tenant, dep)
        else:
            permit.fail()
        if e.retry_after:
            dep.health.limited_until = time.monotonic() + e.retry_after
        return 0.0

    def _none_usable(self, deployments: list[Deployment], needs: frozenset[str]) -> GatewayError:
        now = time.monotonic()
        soonest = min(d.health.usable_in(now) for d in deployments if needs <= d.features)
        return GatewayError(503, "no_provider_available", "No provider is available", max(1.0, soonest))

    def finish(
        self, call: Call, dep: Deployment | None, req: ChatRequest, usage: Usage | None, status: str,
        stream: bool, estimated: bool = False,
    ) -> None:  # fmt: skip
        if call.counted:
            call.counted = False
            self._open[call.tenant] -= 1
            if not self._open[call.tenant]:
                del self._open[call.tenant]
        usage = usage or Usage()
        total = time.perf_counter() - call.started
        with contextlib.suppress(Exception):  # accounting must never fail a request
            self._record(
                UsageRow(
                    request_id=call.request_id, tenant=call.tenant,
                    model=req.model if req.model in self.models else "(unknown)",  # callers can send anything
                    provider=dep.provider.name if dep else None,
                    tokens_in=usage.prompt_tokens, tokens_out=usage.completion_tokens, estimated=estimated,
                    cost=dep.cost(usage.prompt_tokens, usage.completion_tokens) if dep else 0.0,
                    # For a stream, upstream_s stops at the first chunk, so overhead is not defined.
                    overhead_ms=None if stream else max(0.0, total - call.upstream_s) * 1000,
                    status=status, stream=stream,
                )
            )  # fmt: skip
