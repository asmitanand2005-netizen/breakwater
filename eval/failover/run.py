"""How many requests survive when the preferred provider breaks. Rules: PROTOCOL.md.

make failover                                 the full protocol, about 30 minutes
python -m eval.failover.run --smoke           does the script work? saves nothing
python -m eval.failover.run --report FILE     print the table of a saved run
"""

import argparse
import asyncio
import contextlib
import datetime
import json
import os
import platform
import random
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg
import uvloop

from bench.mock_provider.server import content

ROOT = Path(__file__).resolve().parents[2]
RESULTS = Path(__file__).parent / "results"
PG = "postgresql://test:test@127.0.0.1:55432"  # tests/compose.yaml
REPEATS = 5
SEED = 20261229
WARMUP_S = 10
PASS = 0.99
CONTROL_PASS = 0.999
LATE_S = 1.0
CLIENT_TIMEOUT_S = 60
EXPECTED = "".join(content(37))

CONFIG = """
host = "127.0.0.1"
port = {port}
workers = 4
[providers.a]
kind = "openai_compatible"
base_url = "{mock}/p/a/v1"
[providers.b]
kind = "openai_compatible"
base_url = "{mock}/p/b/v1"
[[models.chat]]
provider = "a"
model = "mock"
input_price = 1.0
output_price = 1.0
[[models.chat]]
provider = "b"
model = "mock"
input_price = 2.0
output_price = 2.0
"""


@dataclass(frozen=True)
class Scenario:
    name: str
    rate: int  # requests a second while counting; 0: all at the same instant
    requests: int
    fault: dict[str, Any]
    warmup_rate: int
    warmup_s: int = WARMUP_S


FAST_500 = {"fault": "500", "error_delay_ms": 200}
SCENARIOS = [
    Scenario("control", 400, 24_000, {"fault": "ok"}, 400),
    Scenario("steady-200", 200, 12_000, FAST_500, 200),
    Scenario("steady-400", 400, 24_000, FAST_500, 400),
    Scenario("burst-400", 0, 400, FAST_500, 10),
    Scenario("slow-50", 50, 3_000, {"fault": "500", "error_delay_ms": 5000}, 50),
]


@dataclass
class Tally:
    second: list[int]  # planned requests by second
    good: list[int] = field(default_factory=list)
    reasons: Counter[str] = field(default_factory=Counter)
    sent: int = 0
    late: int = 0
    open: int = 0
    most_open: int = 0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def ask(http: aiohttp.ClientSession, url: str, label: str, stream: bool) -> str:
    """'ok', or why it does not count as a success."""
    messages = [{"role": "user", "content": f"Request {label}: say something short."}]
    body = {"model": "chat", "stream": stream, "max_tokens": 64, "messages": messages}
    try:
        async with http.post(url, json=body) as r:
            raw = await r.read()
    except TimeoutError:
        return "client timeout"
    except aiohttp.ClientError as e:
        return type(e).__name__
    if r.status != 200:
        with contextlib.suppress(ValueError, KeyError, TypeError):
            return f"{r.status} {json.loads(raw)['error']['code']}"
        return str(r.status)
    try:
        return judge(raw, stream)
    except (ValueError, KeyError, IndexError, TypeError):
        return "200 but unreadable"


def judge(raw: bytes, stream: bool) -> str:
    """Whether the body of a 200 is the complete answer."""
    if not stream:
        text = json.loads(raw)["choices"][0]["message"]["content"]
        return "ok" if text == EXPECTED else "200 but wrong text"
    events = [x[5:].strip() for x in raw.split(b"\n") if x.startswith(b"data:")]
    parsed = [json.loads(e) for e in events if e != b"[DONE]"]
    if any("error" in p for p in parsed):
        return "200 but error event"
    text = "".join(c["delta"].get("content") or "" for p in parsed for c in p["choices"])
    return "ok" if text == EXPECTED and events[-1] == b"[DONE]" else "200 but incomplete stream"


async def send(http: aiohttp.ClientSession, url: str, rate: int, n: int, label: str) -> Tally:
    """Open loop: request i is sent i/rate seconds after the start, whatever became of the others."""
    due = [i / rate if rate else 0.0 for i in range(n)]
    t = Tally([0] * (int(due[-1]) + 1))
    t.good = [0] * len(t.second)
    for d in due:
        t.second[int(d)] += 1

    async def one(i: int) -> None:
        t.sent += 1
        t.open += 1
        t.most_open = max(t.most_open, t.open)
        t.late += time.perf_counter() - (start + due[i]) > LATE_S
        try:
            outcome = await ask(http, url, f"{label}-{i}", stream=i % 5 == 0)
        finally:
            t.open -= 1
        if outcome == "ok":
            t.good[int(due[i])] += 1
        else:
            t.reasons[outcome] += 1

    start = time.perf_counter()
    async with asyncio.TaskGroup() as group:
        for i, d in enumerate(due):
            if (wait := start + d - time.perf_counter()) > 0:
                await asyncio.sleep(wait)
            group.create_task(one(i))
    return t


@contextlib.contextmanager
def process(*args: str, **env: str):
    p = subprocess.Popen(
        [sys.executable, "-m", *args], cwd=ROOT, env={**os.environ, **env}, start_new_session=True
    )
    try:
        yield p
    finally:
        p.terminate()
        try:
            p.wait(40)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()


async def ready(http: aiohttp.ClientSession, url: str) -> None:
    async with asyncio.timeout(60):
        while True:
            with contextlib.suppress(aiohttp.ClientError):
                async with http.get(url) as r:
                    if r.status == 200:
                        return
            await asyncio.sleep(0.1)


async def repeat(sc: Scenario) -> dict[str, Any]:
    """One fresh gateway, mock and database, and one count."""
    name = f"failover_{secrets.token_hex(4)}"
    dsn = f"{PG}/{name}"
    admin = await asyncpg.connect(f"{PG}/test")
    await admin.execute(f"CREATE DATABASE {name}")
    port, mock_port = free_port(), free_port()
    mock = f"http://127.0.0.1:{mock_port}"
    gateway = f"http://127.0.0.1:{port}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "gateway.toml"
            config.write_text(f"grpc_port = {free_port()}\n" + CONFIG.format(port=port, mock=mock))
            cli = ["breakwater.cli", "--config", str(config)]

            def once(*args: str) -> str:
                command = [sys.executable, "-m", *cli, *args]
                env = {**os.environ, "DATABASE_URL": dsn}
                return subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout

            once("migrate")
            key = once("create-key", "--tenant", "failover").split()[-1]
            mock_args = ["bench.mock_provider.server", "--host", "127.0.0.1", "--port", str(mock_port)]
            with process(*mock_args), process(*cli, "serve", DATABASE_URL=dsn):
                async with aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(limit=0),
                    timeout=aiohttp.ClientTimeout(total=CLIENT_TIMEOUT_S),
                    headers={"Authorization": f"Bearer {key}"},
                ) as http:
                    return await count(http, sc, gateway, mock)
    finally:
        await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        await admin.close()


async def count(http: aiohttp.ClientSession, sc: Scenario, gateway: str, mock: str) -> dict[str, Any]:
    await ready(http, f"{mock}/health")
    await ready(http, f"{gateway}/health")
    await asyncio.sleep(2)  # the other three workers
    url = f"{gateway}/v1/chat/completions"
    finished: asyncio.Task[Tally]
    async with asyncio.TaskGroup() as group:
        # Warm-up requests may still be under way when counting starts, as in real life.
        finished = group.create_task(send(http, url, sc.warmup_rate, sc.warmup_rate * sc.warmup_s, "warm"))
        await asyncio.sleep(sc.warmup_s)
        before = await provider_counts(http, mock)
        async with http.post(f"{mock}/_mock/scenario", json={"provider": "a", **sc.fault}) as r:
            r.raise_for_status()
        t = await send(http, url, sc.rate, sc.requests, "count")
    warm = finished.result()
    after = await provider_counts(http, mock)
    ok = sum(t.good)
    why = [f"{t.late} requests were sent more than {LATE_S:.0f} s late"] if t.late else []
    return {
        "planned": sc.requests, "sent": t.sent, "ok": ok, "rate": ok / sc.requests,
        "failures": dict(t.reasons), "planned_by_second": t.second, "ok_by_second": t.good,
        "most_open_at_once": t.most_open, "warmup_failed": sum(warm.reasons.values()),
        "provider_requests": {k: after[k] - before.get(k, 0) for k in after},
        "valid": not why, "why_invalid": why,
    }  # fmt: skip


async def provider_counts(http: aiohttp.ClientSession, mock: str) -> dict[str, int]:
    async with http.get(f"{mock}/_mock/stats") as r:
        return (await r.json())["counts"]


def first_seconds(run: dict[str, Any], n: int = 10) -> tuple[int, int]:
    return sum(run["ok_by_second"][:n]), sum(run["planned_by_second"][:n])


def summarise(runs: list[dict[str, Any]], scenarios: list[Scenario], repeats: int) -> list[dict[str, Any]]:
    rows = []
    for sc in scenarios:
        mine = [r for r in runs if r["scenario"] == sc.name]
        done = [r for r in mine if "ok" in r]
        need = CONTROL_PASS if sc.name == "control" else PASS
        rates = [r["rate"] for r in done]
        early = [first_seconds(r) for r in done]
        rows.append({
            "scenario": sc.name, "repeats": repeats, "valid": sum(r["valid"] for r in mine),
            "planned": sum(r["planned"] for r in done), "ok": sum(r["ok"] for r in done),
            "lowest": min(rates, default=0.0), "highest": max(rates, default=0.0),
            "first_10_s": sum(e[0] for e in early) / max(1, sum(e[1] for e in early)),
            "needed": need,
            "passed": sum(r["valid"] and r["rate"] >= need for r in mine) == repeats,
        })  # fmt: skip
    return rows


def percent(x: float) -> str:
    """Rounded down, so that 98.99% never reads as 99.0%."""
    return f"{int(x * 10_000 + 1e-9) / 100:.2f}%"


def table(rows: list[dict[str, Any]]) -> str:
    lines = [
        "| Scenario | Succeeded | Rate | Lowest to highest repeat | First 10 s | Valid | Needed | |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(
            f"| {r['scenario']} | {r['ok']:,} of {r['planned']:,} | {percent(r['ok'] / max(1, r['planned']))}"
            f" | {percent(r['lowest'])} to {percent(r['highest'])} | {percent(r['first_10_s'])}"
            f" | {r['valid']}/{r['repeats']} | {percent(r['needed'])} | {'pass' if r['passed'] else 'FAIL'} |"
        )
    if not next((r["passed"] for r in rows if r["scenario"] == "control"), False):
        lines += ["", "The control did not pass: nothing here may be quoted."]
    return "\n".join(lines)


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def cpu_model() -> str:
    lines = Path("/proc/cpuinfo").read_text().splitlines()
    return next(x for x in lines if x.startswith("model name")).split(":")[1].strip()


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    if a.report:
        saved = json.loads(a.report.read_text())
        print(table(summarise(saved["runs"], SCENARIOS, REPEATS)))
        return
    scenarios, repeats = SCENARIOS, REPEATS
    if a.smoke:
        repeats = 1
        scenarios = [
            replace(s, rate=s.rate // 10, warmup_rate=max(5, s.warmup_rate // 10), warmup_s=2,
                    requests=s.requests // 100 if s.rate else 40)
            for s in SCENARIOS
        ]  # fmt: skip
    # Results of this test do not make the tree dirty, everything else does.
    if not a.smoke and git("status", "--porcelain", "--", ".", ":!eval/failover/results"):
        raise SystemExit("commit first: a full run must be traceable to a commit")
    sha, now = git("rev-parse", "HEAD"), datetime.datetime.now(datetime.UTC)
    path = RESULTS / f"{now:%Y%m%d-%H%M%S}-{sha[:8]}.json"
    doc: dict[str, Any] = {
        "protocol": "eval/failover/PROTOCOL.md", "label": "WSL2 laptop, success rates only",
        "complete": False,
        "git_sha": sha, "started": now.isoformat(timespec="seconds"), "seed": SEED,
        "cpu": cpu_model(), "kernel": platform.release(),
        "scenarios": [asdict(s) for s in scenarios],
    }  # fmt: skip
    runs: list[dict[str, Any]] = []
    rng = random.Random(SEED)
    for i in range(repeats):
        for sc in rng.sample(scenarios, len(scenarios)):
            try:
                result = await repeat(sc)
            except Exception as e:  # published as an invalid repeat, not a gap
                result = {"valid": False, "why_invalid": [f"{type(e).__name__}: {e}"[:500]]}
            runs.append({"scenario": sc.name, "repeat": i + 1} | result)
            shown = percent(result["rate"]) if "rate" in result else "-"
            clock = f"{datetime.datetime.now(datetime.UTC):%H:%M:%S}"
            verdict = result["why_invalid"] or "valid"
            print(
                f"{clock} repeat {i + 1} {sc.name}: {shown}, {result.get('failures')}, {verdict}", flush=True
            )
            doc |= {"complete": len(runs) == repeats * len(scenarios)}
            doc |= {"summary": summarise(runs, scenarios, repeats), "runs": runs}
            if not a.smoke:
                path.write_text(json.dumps(doc, indent=1) + "\n")
    print(table(doc["summary"]))
    print("smoke test: not a result, nothing saved" if a.smoke else f"saved {path.relative_to(ROOT)}")


if __name__ == "__main__":
    uvloop.run(main())
