import asyncio
import contextlib
import os
import secrets
import socket
from dataclasses import dataclass

import aiohttp
import asyncpg
import msgspec
import pytest
import uvicorn
from aiohttp import web

from bench.mock_provider.server import make_app
from breakwater.app import App
from breakwater.config import Config
from breakwater.db import migrate

PG = "postgresql://test:test@127.0.0.1:55432"


def free_port() -> int:
    """Below 32768, where the kernel starts to take ports for outgoing connections. From up there another
    test's connection could take the port before our server binds it, and that ended a whole worker."""
    while True:
        port = 10_000 + secrets.randbelow(20_000)
        with socket.socket() as s, contextlib.suppress(OSError):
            s.bind(("127.0.0.1", port))
            return port


@pytest.fixture
async def mock_url():
    runner = web.AppRunner(make_app(), handler_cancellation=True)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port, shutdown_timeout=0.1).start()
    yield f"http://127.0.0.1:{port}"
    await asyncio.wait_for(runner.cleanup(), 5)


@pytest.fixture
async def database():
    """A fresh, migrated database. Run `make services` first."""
    name = f"t_{secrets.token_hex(6)}"
    admin = await asyncpg.connect(f"{PG}/test")
    await admin.execute(f"CREATE DATABASE {name}")
    await migrate(f"{PG}/{name}")
    yield f"{PG}/{name}"
    await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await admin.close()


@contextlib.asynccontextmanager
async def run_gateway(cfg: dict):
    """A real gateway worker (uvicorn, REST and gRPC) on free ports, inside this test's event loop."""
    port, grpc_port = free_port(), free_port()
    config = msgspec.convert({"port": port, "grpc_port": grpc_port, "database_url_env": None} | cfg, Config)
    app = App(config)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on", loop="asyncio")
    )
    server.install_signal_handlers = lambda: None
    task = asyncio.create_task(server.serve())
    while not server.started:
        assert not task.done(), task
        await asyncio.sleep(0.01)
    try:
        yield Running(f"http://127.0.0.1:{port}", f"127.0.0.1:{grpc_port}", app)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)


@dataclass
class Running:
    url: str
    grpc: str
    app: App

    @property
    def gateway(self):
        return self.app.worker.gateway


def provider(mock_url: str, name: str, **kw) -> dict:
    return {"kind": "openai_compatible", "base_url": f"{mock_url}/p/{name}/v1"} | kw


def deployment(provider: str, price: float = 1.0, model: str = "mock", **kw) -> dict:
    return {"provider": provider, "model": model, "input_price": price, "output_price": price} | kw


@dataclass
class Mock:
    url: str
    http: aiohttp.ClientSession

    async def set(self, provider: str, **scenario) -> None:
        async with self.http.post(f"{self.url}/_mock/scenario", json={"provider": provider, **scenario}) as r:
            assert r.status == 200, await r.text()

    async def stats(self) -> dict:
        async with self.http.get(f"{self.url}/_mock/stats") as r:
            return await r.json()


@pytest.fixture
async def mock(mock_url):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        yield Mock(mock_url, s)


@pytest.fixture
async def two(mock):
    """Model "chat" on provider a (cheap, always first choice) and b (dear)."""
    os.environ["GEMINI_TEST_KEY"] = "gemini-key"
    for p in "ab":
        await mock.set(p, delay_ms=0, chunk_ms=0, chunks=5)
    cfg = {
        "providers": {"a": provider(mock.url, "a"), "b": provider(mock.url, "b")},
        "models": {"chat": [deployment("a", 1), deployment("b", 2)], "only-a": [deployment("a", 1)]},
        "cost_weight": 1.0,
    }
    async with run_gateway(cfg) as g:
        yield g


def chat_body(model: str = "chat", **kw) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "hi there"}]} | kw
