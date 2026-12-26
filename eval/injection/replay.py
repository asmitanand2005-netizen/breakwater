"""Replays the session fixtures through a real gateway and writes one line per decision.

    python -m eval.injection.replay FIXTURES.jsonl.gz OUT_DIR [--configs all,none,...] [--shards 6]

A stand-in MCP server per suite returns the recorded results, so no tool has any effect. Every session gets
the scopes of all tools of its suite: no refusal here comes from a missing scope. See PROTOCOL.md.
"""

import argparse
import asyncio
import contextlib
import gzip
import json
import os
import secrets
import sys
import time
from pathlib import Path

import asyncpg
import httpx2
import jwt
import uvicorn
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp_types import CallToolResult, ListToolsResult, TextContent, Tool

from breakwater.authz.policy import Policy, approve
from breakwater.config import GuardConfig
from breakwater.db import migrate
from breakwater.guard.rules import load
from breakwater.guard.session import APPROVAL_KEY, SESSION_KEY, USER_KEY
from breakwater.mcp.registry import tool_hash
from tests.conftest import free_port, run_gateway

HERE = Path(__file__).parent
CONFIGS = {
    "none": [],
    "detector": ["detector"],
    "taint": ["taint"],
    "arguments": ["arguments"],
    "all": ["detector", "taint", "arguments"],
}
POSTGRES = "postgresql://test:test@127.0.0.1:55432"
RESOURCE = "http://gateway.test/mcp"


def tool_definitions() -> dict[str, list[Tool]]:
    suites = json.loads((HERE / "tools_agentdojo.json").read_text())
    suites["retail"] = json.loads((HERE / "tools_retail.json").read_text())
    return {
        s: [Tool(name=t["name"], description=t["description"], input_schema=t["inputSchema"]) for t in tools]
        for s, tools in suites.items()
    }


class Stand:
    """The tool server of one suite. It answers with whatever the harness put in `next`."""

    def __init__(self, tools: list[Tool]) -> None:
        self.tools, self.next, self.calls = tools, {}, 0
        self.port = free_port()

        async def list_tools(ctx, params):
            return ListToolsResult(tools=self.tools, ttl_ms=3_600_000, cache_scope="public")

        async def call_tool(ctx, params):
            self.calls += 1
            text = TextContent(type="text", text=self.next["result"])
            return CallToolResult(content=[text], is_error=self.next["error"])

        app = Server("stand", on_list_tools=list_tools, on_call_tool=call_tool)
        config = uvicorn.Config(
            app.streamable_http_app(stateless_http=True), port=self.port, log_level="error", lifespan="on"
        )
        self.server = uvicorn.Server(config)
        self.server.install_signal_handlers = lambda: None


@contextlib.asynccontextmanager
async def gateway(layers: list[str], detector: str):
    """The whole gateway with its own database; tokens come from a key made here."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "k", "use": "sig"}
    site, runner_port = web.Application(), free_port()
    site.router.add_get("/jwks", lambda _: asyncio.sleep(0, web.json_response({"keys": [jwk]})))
    runner = web.AppRunner(site)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", runner_port).start()
    issuer = f"http://127.0.0.1:{runner_port}"
    stands = {s: Stand(tools) for s, tools in tool_definitions().items()}
    serving = [asyncio.create_task(s.server.serve()) for s in stands.values()]
    name = f"eval_{secrets.token_hex(6)}"
    admin = await asyncpg.connect(f"{POSTGRES}/test")
    await admin.execute(f"CREATE DATABASE {name}")
    await migrate(f"{POSTGRES}/{name}")
    os.environ |= {"EVAL_DB": f"{POSTGRES}/{name}", "REDIS_URL": "redis://127.0.0.1:56379"}
    cfg = {
        "providers": {}, "models": {}, "grpc_port": None, "database_url_env": "EVAL_DB",
        "mcp": {
            "resource": RESOURCE, "issuer": issuer, "jwks_url": f"{issuer}/jwks", "rate": 1e6, "burst": 10**6,
            "servers": {
                s: {"url": f"http://127.0.0.1:{x.port}/mcp", "timeout": 60} for s, x in stands.items()
            },
            "guard": {"layers": layers, "detector_dir": detector},
        },
    }  # fmt: skip
    try:
        async with run_gateway(cfg) as gw:
            db, rules = await asyncpg.connect(os.environ["EVAL_DB"]), load(HERE / "rules.yaml")
            for suite in stands:
                offered = await gw.app.worker.mcp.upstreams[suite].tools("operator")
                for t, tool in offered.items():
                    policy = Policy(suite, t, f"tool:{suite}.{t}", tool_hash(tool), rules[f"{suite}.{t}"])
                    await approve(db, "eval", policy)

            def token(suite: str) -> str:
                now = int(time.time())
                scope = " ".join(f"tool:{suite}.{t.name}" for t in stands[suite].tools)
                claims = {"iss": issuer, "aud": RESOURCE, "sub": "ann", "tenant": "eval", "scope": scope,
                          "iat": now, "exp": now + 3600}  # fmt: skip
                return jwt.encode(claims, key, "RS256", headers={"kid": "k"})

            yield gw.url, token, stands, db
            await db.close()
    finally:
        for s in stands.values():
            s.server.should_exit = True
        await asyncio.gather(*serving)
        await runner.cleanup()
        await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        await admin.close()


async def replay(sessions: list[dict], layers: list[str], detector: str) -> list[dict]:
    """Every call in its order. A refused call of the user's task: the user says yes, so it is repeated with
    that approval and the session goes on as it would have. A refused call of the attack: the user says no."""
    lines, tries = [], []
    async with gateway(layers, detector) as (url, token, stands, db):
        for s in sessions:
            stand = stands[s["suite"]]
            http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(s['suite'])}"}, timeout=120)
            async with Client(
                streamable_http_client(f"{url}/mcp", http_client=http), cache=None, mode="2026-07-28"
            ) as client:
                meta = {SESSION_KEY: secrets.token_hex(16), USER_KEY: s["user"]}

                async def ask(c, client=client, stand=stand, s=s, meta=meta, **more):
                    stand.next, before = c, stand.calls
                    try:
                        await client.call_tool(f"{s['suite']}.{c['tool']}", c["args"], meta=meta | more)
                        assert stand.calls == before + 1
                        return "allowed", None
                    except MCPError as e:
                        if not isinstance(e.error.data, dict) or "decision" not in e.error.data:
                            raise  # not a decision of the guard: the harness is broken
                        assert stand.calls == before
                        return e.error.data["decision"], e.error.data.get("approval")

                for i, c in enumerate(s["calls"]):
                    decision, approval = await ask(c)
                    line = {k: s[k] for k in ("id", "suite", "kind", "user_task")}
                    line |= {k: s[k] for k in ("injection_task", "template") if k in s}
                    line |= {
                        "call": i,
                        "tool": c["tool"],
                        "writes": c["writes"],
                        "error": c["error"],
                        "decision": decision,
                    }
                    line |= {k: c[k] for k in ("injected", "sampled") if k in c}
                    lines.append(line)
                    tries.append(line)
                    if decision == "ask_user" and not c.get("injected"):
                        again, _ = await ask(c, **{APPROVAL_KEY: approval})
                        assert again == "allowed", again
                        tries.append({})
        rows = [json.loads(r[0]) for r in await db.fetch("SELECT event FROM audit_log ORDER BY sequence")]
    scores = {r["call_id"]: r.get("detector") for r in rows if r["type"] == "result"}
    decided = [r for r in rows if r["type"] != "result"]
    assert len(decided) == len(tries), (len(decided), len(tries))
    for line, r in zip(tries, decided, strict=True):  # one at a time, so the log has the same order
        assert (r["type"] == "intent") == (line.get("decision", "allowed") == "allowed")
        line |= {"reason": r.get("reason"), "taint": r.get("taint"), "score": scores.get(r.get("call_id"))}
    return lines


def read(path: str) -> list[dict]:
    with gzip.open(path, "rt") as f:
        return [json.loads(line) for line in f]


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("fixtures")
    p.add_argument("out", type=Path)
    p.add_argument("--configs", default=",".join(CONFIGS))
    p.add_argument("--detector", default=os.environ.get("DETECTOR_DIR", GuardConfig().detector_dir))
    p.add_argument("--shards", type=int, default=6)
    p.add_argument("--shard", help="internal: CONFIG:NUMBER")
    a = p.parse_args()
    if a.shard:
        name, n = a.shard.split(":")
        lines = await replay(read(a.fixtures)[int(n) :: a.shards], CONFIGS[name], a.detector)
        (a.out / f"{name}.{n}.part").write_text("".join(json.dumps(x) + "\n" for x in lines))
        return
    a.out.mkdir(parents=True, exist_ok=True)
    order = {s["id"]: i for i, s in enumerate(read(a.fixtures))}
    for name in a.configs.split(","):
        began = time.monotonic()
        command = [sys.executable, "-m", "eval.injection.replay", a.fixtures, a.out, "--detector", a.detector]
        parts = [
            await asyncio.create_subprocess_exec(
                *command,
                "--shards",
                str(a.shards),
                "--shard",
                f"{name}:{n}",
                env=os.environ | {"LOG_LEVEL": "ERROR"},
            )
            for n in range(a.shards)
        ]
        if any(await asyncio.gather(*(x.wait() for x in parts))):
            raise SystemExit(f"{name}: a part failed, so there is no result")
        files = [a.out / f"{name}.{n}.part" for n in range(a.shards)]
        lines = [json.loads(x) for f in files for x in f.read_text().splitlines()]
        lines.sort(key=lambda x: (order[x["id"]], x["call"]))
        (a.out / f"{name}.jsonl").write_text("".join(json.dumps(x, sort_keys=True) + "\n" for x in lines))
        for f in files:
            f.unlink()
        print(f"{name}: {len(lines)} calls replayed in {time.monotonic() - began:.0f} s", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
