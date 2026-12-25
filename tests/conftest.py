import asyncio
import socket

import pytest
from aiohttp import web

from bench.mock_provider.server import make_app


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def mock_url():
    runner = web.AppRunner(make_app(), handler_cancellation=True)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port, shutdown_timeout=0.1).start()
    yield f"http://127.0.0.1:{port}"
    await asyncio.wait_for(runner.cleanup(), 5)
