"""gRPC in front of the same core. Errors carry the REST error code in trailing metadata."""

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import grpc
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind

from breakwater.core.errors import GatewayError
from breakwater.core.pipeline import Call, Gateway
from breakwater.transport import convert
from breakwater.transport.rest import INTERNAL, MAX_BODY, WRITE_SECONDS
from breakwater.v1 import gateway_pb2 as pb
from breakwater.v1 import gateway_pb2_grpc as rpc

tracer = trace.get_tracer("breakwater")
log = logging.getLogger("breakwater")
S = grpc.StatusCode
STATUS = {
    400: S.INVALID_ARGUMENT, 401: S.UNAUTHENTICATED, 403: S.PERMISSION_DENIED, 404: S.NOT_FOUND,
    408: S.CANCELLED,     413: S.RESOURCE_EXHAUSTED, 422: S.INVALID_ARGUMENT, 429: S.RESOURCE_EXHAUSTED,
    502: S.UNAVAILABLE, 503: S.UNAVAILABLE, 504: S.DEADLINE_EXCEEDED,
}  # fmt: skip


class Service(rpc.GatewayServiceServicer):
    def __init__(self, gateway: Gateway, authenticate: Callable[[str], Awaitable[str]]) -> None:
        self._gw, self._authenticate = gateway, authenticate

    @contextlib.asynccontextmanager
    async def _call(self, method: str, context: Any) -> AsyncIterator[Call]:
        """Request id, root span, key check and error mapping. A client cancel cancels this task."""
        meta = {k: v for k, v in context.invocation_metadata() or () if isinstance(v, str)}
        request_id = secrets.token_hex(16)
        ids = (("x-request-id", request_id),)
        await context.send_initial_metadata(ids)
        name = f"breakwater.v1.GatewayService/{method}"
        with tracer.start_as_current_span(name, propagate.extract(meta), SpanKind.SERVER) as span:
            span.set_attribute("rpc.system.name", "grpc")
            span.set_attribute("breakwater.request_id", request_id)
            try:
                with tracer.start_as_current_span("authentication"):
                    tenant = await self._authenticate(meta.get("authorization", ""))
                yield Call(request_id, tenant, span)
            except GatewayError as e:
                span.set_attribute("error.type", e.code)
                trailing = [("breakwater-error-code", e.code)]
                if e.retry_after is not None:
                    trailing.append(("retry-after", str(max(1, round(e.retry_after)))))
                await context.abort(STATUS.get(e.status, S.UNKNOWN), e.message, tuple(trailing))
            except Exception:
                log.exception("request %s failed", request_id)
                span.set_attribute("error.type", INTERNAL.code)
                await context.abort(S.INTERNAL, INTERNAL.message, (("breakwater-error-code", INTERNAL.code),))

    async def CreateChatCompletion(
        self, request: pb.CreateChatCompletionRequest, context: Any
    ) -> pb.CreateChatCompletionResponse:
        async with self._call("CreateChatCompletion", context) as call:
            reply = await self._gw.complete(convert.request(request.request, stream=False), call)
            return pb.CreateChatCompletionResponse(completion=convert.completion(reply))
        raise AssertionError("abort always raises")

    async def StreamChatCompletion(self, request: pb.StreamChatCompletionRequest, context: Any) -> None:
        async with self._call("StreamChatCompletion", context) as call:
            stream = await self._gw.stream(convert.request(request.request, stream=True), call)
            try:
                async for chunk in stream:
                    try:
                        async with asyncio.timeout(WRITE_SECONDS):
                            await context.write(pb.StreamChatCompletionResponse(chunk=convert.chunk(chunk)))
                    except TimeoutError:
                        raise GatewayError(408, "client_too_slow", "The client stopped reading") from None
            finally:
                await stream.close()

    async def ListModels(self, request: pb.ListModelsRequest, context: Any) -> pb.ListModelsResponse:
        async with self._call("ListModels", context):
            models = [pb.Model(id=name, created=created) for name, created in self._gw.list_models()]
            return pb.ListModelsResponse(models=models)
        raise AssertionError("abort always raises")


async def serve(
    gateway: Gateway, authenticate: Callable[[str], Awaitable[str]], address: str
) -> grpc.aio.Server:
    server = grpc.aio.server(
        options=[
            ("grpc.so_reuseport", 1),  # every worker listens on the same port
            ("grpc.max_receive_message_length", MAX_BODY),
        ]
    )
    rpc.add_GatewayServiceServicer_to_server(Service(gateway, authenticate), server)
    server.add_insecure_port(address)
    await server.start()
    return server
