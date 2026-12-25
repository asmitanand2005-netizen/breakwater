"""Which HTTP client and server cost least? Measures CPU time per request, not latency.

python -m bench.choices.http_stack     (about a minute; alternates the order, reports every round)
"""

import asyncio
import os
import signal
import statistics
import subprocess
import sys
import time

import aiohttp
import httpx
import uvloop

MOCK, GATEWAY = 19000, 19001
BODY = {"model": "mock-fast", "messages": [{"role": "user", "content": "hi"}]}
N, CONCURRENCY = 3000, 100
CONFIG = f"""
port = {GATEWAY}
workers = 1
database_url_env = ""
[providers.mock]
kind = "openai_compatible"
base_url = "http://127.0.0.1:{MOCK}/v1"
[[models.mock-fast]]
provider = "mock"
model = "mock-fast"
input_price = 1.0
output_price = 1.0
"""


async def many(send) -> None:  # type: ignore[no-untyped-def]
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one() -> None:
        async with gate:
            assert await send() == 200

    await asyncio.gather(*(one() for _ in range(N)))


async def with_aiohttp(port: int) -> None:
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as s:

        async def send() -> int:
            async with s.post(f"http://127.0.0.1:{port}/v1/chat/completions", json=BODY) as r:
                await r.read()
                return r.status

        await many(send)


async def with_httpx(port: int) -> None:
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=None), timeout=30) as s:

        async def send() -> int:
            return (await s.post(f"http://127.0.0.1:{port}/v1/chat/completions", json=BODY)).status_code

        await many(send)


def tree_cpu(pid: int) -> float:
    """CPU seconds of a process and its children."""
    out = subprocess.run(["ps", "-o", "pid=", "--ppid", str(pid)], capture_output=True, text=True).stdout
    total = 0.0
    for p in [pid, *map(int, out.split())]:
        with open(f"/proc/{p}/stat") as f:
            v = f.read().rsplit(")", 1)[1].split()
        total += (int(v[11]) + int(v[12])) / os.sysconf("SC_CLK_TCK")
    return total


def wait_for(port: int) -> None:
    import urllib.request

    for _ in range(200):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health")
            return
        except OSError:
            time.sleep(0.1)
    raise SystemExit(f"nothing on {port}")


SERVERS = {
    "uvicorn+uvloop+httptools": ["uvicorn", "--loop", "uvloop", "--http", "httptools", "--no-access-log",
                                 "--log-level", "warning"],
    "granian": ["granian", "--interface", "asgi", "--loop", "uvloop", "--no-access-log",
                "--log-level", "warning"],
}  # fmt: skip


def main() -> None:
    os.makedirs("bench/out", exist_ok=True)
    with open("bench/out/choices.toml", "w") as f:
        f.write(CONFIG)
    env = {**os.environ, "BREAKWATER_CONFIG": "bench/out/choices.toml", "LOG_LEVEL": "WARNING"}
    mock = subprocess.Popen([sys.executable, "-m", "bench.mock_provider.server", "--port", str(MOCK)])
    try:
        wait_for(MOCK)
        cost: dict[str, list[float]] = {}
        for i in range(5):
            for name, fn in list({"aiohttp": with_aiohttp, "httpx": with_httpx}.items())[
                :: 1 if i % 2 else -1
            ]:
                t = time.process_time()
                uvloop.run(fn(MOCK))
                cost.setdefault(f"client {name}", []).append((time.process_time() - t) * 1000 / N)
        for i in range(4):
            for name, cmd in list(SERVERS.items())[:: 1 if i % 2 else -1]:
                p = subprocess.Popen(
                    [sys.executable, "-m", *cmd, "--host", "127.0.0.1", "--port", str(GATEWAY), "--factory",
                     "breakwater.app:create"], env=env,
                )  # fmt: skip
                wait_for(GATEWAY)
                uvloop.run(with_aiohttp(GATEWAY))  # warm up
                before = tree_cpu(p.pid)
                uvloop.run(with_aiohttp(GATEWAY))
                cost.setdefault(f"server {name}", []).append((tree_cpu(p.pid) - before) * 1000 / N)
                p.send_signal(signal.SIGINT)
                p.wait(20)
        for k, v in cost.items():
            print(f"{k:34} {statistics.median(v):.3f} ms CPU per request, rounds {[round(x, 3) for x in v]}")
    finally:
        mock.terminate()


if __name__ == "__main__":
    main()
