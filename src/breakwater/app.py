"""Wires one worker process together: ASGI lifespan, REST routes and the gRPC server."""

import asyncio
import logging
import os
from collections.abc import Callable
from typing import Any

import asyncpg

from breakwater.authz.keys import KeyStore
from breakwater.config import Config, build_models, load
from breakwater.core.pipeline import Gateway
from breakwater.telemetry import tracing
from breakwater.telemetry.usage import CLOSE_SECONDS, UsageRow, UsageWriter
from breakwater.transport import grpc as grpc_transport
from breakwater.transport.rest import Authenticate, RestApp

log = logging.getLogger("breakwater")


async def anonymous(_: str) -> str:
    return "anonymous"


def discard(_: UsageRow) -> None:
    pass


class Worker:
    """Everything with a lifetime. start() in order, stop() in reverse."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.rest: RestApp | None = None
        self.gateway: Gateway | None = None
        self._pool: asyncpg.Pool | None = None
        self._usage: UsageWriter | None = None
        self._grpc: Any = None
        self._tracing: Any = None
        self.grpc_port = 0
        self.mcp: Any = None

    async def start(self) -> None:
        self._tracing = tracing.setup(self.cfg.tracing)
        authenticate: Authenticate = anonymous
        record: Callable[[UsageRow], None] = discard
        if self.cfg.database_url:
            self._pool = await asyncpg.create_pool(self.cfg.database_url, min_size=1, max_size=5)
            authenticate = KeyStore(self._pool).tenant
            self._usage = UsageWriter(self._pool)
            self._usage.start()
            record = self._usage.add
        models = build_models(self.cfg)
        self.gateway = Gateway(models, self.cfg.cost_weight, record, self.cfg.tenant_concurrency)
        self.rest = RestApp(self.gateway, authenticate)
        if self.cfg.grpc_port is not None:
            address = f"{self.cfg.host}:{self.cfg.grpc_port}"
            self._grpc = await grpc_transport.serve(self.gateway, authenticate, address)
        if self.cfg.mcp:
            if not self._pool:
                raise ValueError("the MCP gateway needs a database for policies and the audit log")
            from breakwater.mcp.proxy import McpApp  # the SDK is slow to import; LLM-only gateways skip it

            self.mcp = McpApp(self.cfg.mcp, self._pool)
            await self.mcp.start()
        log.info("worker ready, models: %s", ", ".join(sorted(models)) or "none")

    async def stop(self) -> None:
        if self._grpc:
            await self._grpc.stop(grace=30)
        if self.mcp:
            await self.mcp.stop()
        if self.gateway:
            await self.gateway.close()
        if self._usage:
            await self._usage.close()
        if self._pool:
            try:
                await asyncio.wait_for(self._pool.close(), CLOSE_SECONDS)
            except TimeoutError:
                self._pool.terminate()  # a silent database must not keep the process alive
        if self._tracing:
            self._tracing.shutdown()


class App:
    def __init__(self, cfg: Config | None = None) -> None:
        self.worker = Worker(cfg or load(os.environ["BREAKWATER_CONFIG"]))

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            if self.worker.mcp and scope["path"] in self.worker.mcp.paths:
                return await self.worker.mcp(scope, receive, send)
            assert self.worker.rest
            return await self.worker.rest(scope, receive, send)
        if scope["type"] == "lifespan":
            await receive()
            try:
                await self.worker.start()
            except Exception as e:
                log.exception("startup failed")
                return await send({"type": "lifespan.startup.failed", "message": str(e)})
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await self.worker.stop()
            await send({"type": "lifespan.shutdown.complete"})


def create() -> App:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(name)s %(message)s"
    )
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # a line per call, with the full URL
    return App()
