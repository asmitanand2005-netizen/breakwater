import asyncio
import contextlib
import json
import math
import os
import re
import signal
import sys
import time
from pathlib import Path

import aiohttp
import asyncpg
import httpx2
import jwt
import pytest
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

from breakwater import cli
from breakwater.audit.verify import verify
from breakwater.authz.policy import Policy, approve
from breakwater.mcp.registry import tool_hash
from tests.conftest import free_port, run_gateway

DEEP = b'{"method":"tools/call","params":' + b'{"x":' * 100_000 + b"0" + b"}" * 100_001
RESOURCE = "http://gateway.test/mcp"
TOY = str(Path(__file__).with_name("toy_mcp_server.py"))
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SCOPES = " ".join(f"tool:toy.{t}" for t in ("add", "slow", "crash", "hog", "whoami", "fail"))
MODERN = {"MCP-Protocol-Version": "2026-07-28", "Accept": "application/json, text/event-stream"}


class Env:
    def __init__(self, url, app, dsn, state, issuer):
        self.url, self.app, self.dsn, self.state, self.issuer = url, app, dsn, state, issuer

    def token(self, scope=SCOPES, *, key=KEY, headers=None, algorithm="RS256", **changes):
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": RESOURCE, "sub": "ann", "tenant": "acme", "scope": scope,
                  "exp": now + 300, "iat": now} | changes  # fmt: skip
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, key, algorithm, headers={"kid": "k1"} | (headers or {}))

    @contextlib.asynccontextmanager
    async def client(self, token=None, **kw):
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token or self.token()}"}, timeout=30)
        async with Client(streamable_http_client(f"{self.url}/mcp", http_client=http), cache=None, **kw) as c:
            yield c

    async def approve(self, *tools, tenant="acme", server="toy"):
        offered = await self.app.worker.mcp.upstreams[server].tools("operator")
        db = await asyncpg.connect(self.dsn)
        for t in tools or offered:
            await approve(db, tenant, Policy(server, t, f"tool:{server}.{t}", tool_hash(offered[t])))
        await db.close()

    async def log(self, chain="acme"):
        db = await asyncpg.connect(self.dsn)
        rows = await db.fetch("SELECT event FROM audit_log WHERE chain_id = $1 ORDER BY sequence", chain)
        await db.close()
        return [json.loads(r["event"]) for r in rows]

    def count(self, what):
        f = self.state / what
        return len(f.read_text().splitlines()) if f.exists() else 0

    async def post(self, body, token=None, **headers):
        auth = {"Authorization": f"Bearer {token or self.token()}"} if token != "" else {}
        data = body if isinstance(body, bytes | str) else json.dumps(body)
        h = {"Content-Type": "application/json", **MODERN, **auth, **headers}
        async with aiohttp.ClientSession() as s, s.post(f"{self.url}/mcp", data=data, headers=h) as r:
            return r.status, r.headers, await r.text()


def call(name, arguments=None, **meta):
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {}} | meta  # fmt: skip
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}, "_meta": meta}}  # fmt: skip


def named(name):
    return {"Mcp-Method": "tools/call", "Mcp-Name": name}


@contextlib.asynccontextmanager
async def environment(database, tmp_path, monkeypatch, *, server=None, **mcp):
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())) | {"kid": "k1", "use": "sig"}

    async def jwks(_):
        return web.json_response({"keys": [jwk]})

    site = web.Application()
    site.router.add_get("/jwks", jwks)
    runner = web.AppRunner(site)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    monkeypatch.setenv("T_DB", database)
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:56379")
    monkeypatch.setenv("TOY_SECRET", "upstream-credential")
    toy = {"command": [sys.executable, TOY, "stdio", str(tmp_path)],
           "timeout": 3, "memory_mb": 300} if server is None else server  # fmt: skip
    issuer = f"http://127.0.0.1:{port}"
    cfg = {"providers": {}, "models": {}, "grpc_port": None, "database_url_env": "T_DB",
           "mcp": {"resource": RESOURCE, "issuer": issuer, "jwks_url": f"{issuer}/jwks",
                   "servers": {"toy": toy}, "rate": 10_000, "burst": 10_000} | mcp}  # fmt: skip
    async with run_gateway(cfg) as gw:
        yield Env(gw.url, gw.app, database, tmp_path, issuer)
    await runner.cleanup()


@pytest.fixture
async def env(database, tmp_path, monkeypatch):
    # Redis is shared between tests, so the tenant's bucket is too; the limit above is far out of reach.
    async with environment(database, tmp_path, monkeypatch) as e:
        yield e


# --- the protocol, from a real client ---


@pytest.mark.parametrize("mode", ["auto", "legacy", "2026-07-28"])
async def test_list_and_call_from_the_official_client(env, mode):
    await env.approve()
    async with env.client(mode=mode) as c:
        names = [t.name for t in (await c.list_tools()).tools]
        assert "toy.add" in names and len(names) == 6
        r = await c.call_tool("toy.add", {"a": 2, "b": 3})
        assert r.content[0].text == "5" and not r.is_error
        assert (await c.call_tool("toy.fail", {})).is_error
    events = await env.log()
    assert [e["type"] for e in events] == ["intent", "result"] * 2
    assert events[0]["call_id"] == events[1]["call_id"] and events[0]["subject"] == "ann"
    assert [e["outcome"] for e in events[1::2]] == ["ok", "tool_error"]
    [report] = await verify(env.dsn, [], None)
    assert report.ok and report.open_intents == []


async def test_headers_that_disagree_with_the_body_are_refused_and_nothing_runs(env):
    await env.approve()
    for headers in (named("toy.slow"), {"Mcp-Method": "tools/list", "Mcp-Name": "toy.add"}, {}):
        status, _, text = await env.post(call("toy.add", {"a": 1, "b": 1}), **headers)
        assert (status, json.loads(text)["error"]["code"]) == (400, -32020), headers
    assert env.count("calls") == 0 and await env.log() == []
    status, _, _ = await env.post(call("toy.add", {"a": 1, "b": 1}), **named("toy.add"))
    assert status == 200


@pytest.mark.parametrize(
    "body", [b"", b"{", b"[]", b"null", b'{"method":"tools/call"}', b"\xff\xfe", b"[" * 5000, DEEP]
)
async def test_malformed_bodies_get_a_4xx(env, body):
    status, _, _ = await env.post(body, **named("toy.add"))
    assert 400 <= status < 500


async def test_too_large_a_body_is_refused(env):
    status, _, _ = await env.post(b" " * (33 << 20))
    assert status == 413


# --- who may do what ---


async def test_metadata_says_where_to_get_a_token(env):
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{env.url}/.well-known/oauth-protected-resource/mcp") as r:
            body = await r.json()
    assert body["resource"] == RESOURCE and body["authorization_servers"] == [env.issuer]


async def test_bad_tokens_get_401(env):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    bad = {
        "garbage": "abc",
        "other service": env.token(aud="http://other.test/mcp"),
        "no audience": env.token(aud=None),
        "expired": env.token(exp=now - 60),
        "no expiry": env.token(exp=None),
        "not yet valid": env.token(nbf=now + 60),
        "other issuer": env.token(iss="http://evil.test"),
        "other key": env.token(key=other),
        "unknown kid": env.token(headers={"kid": "k2"}),
        "no tenant": env.token(tenant=None),
        "unsigned": jwt.encode({"sub": "ann"}, None, "none", headers={"kid": "k1"}),
        "hmac": env.token(key="x" * 32, algorithm="HS256"),
    }
    for why, token in bad.items():
        status, headers, _ = await env.post(call("toy.add"), token=token, **named("toy.add"))
        assert status == 401 and "resource_metadata=" in headers["WWW-Authenticate"], why
    status, headers, _ = await env.post(call("toy.add"), token="", **named("toy.add"))
    assert status == 401 and "error=" not in headers["WWW-Authenticate"]
    assert await env.log() == []


async def test_missing_scope_is_a_logged_403(env):
    await env.approve()
    status, headers, _ = await env.post(
        call("toy.add", {"a": 1}), token=env.token("tool:toy.slow"), **named("toy.add")
    )
    assert status == 403
    assert 'error="insufficient_scope", scope="tool:toy.add"' in headers["WWW-Authenticate"]
    [event] = await env.log()
    assert (event["type"], event["reason"], event["tool"]) == ("refusal", "missing_scope", "toy.add")
    assert env.count("calls") == 0


@pytest.mark.parametrize("name", ["toy.add", "toy.nope", "nope.add", "add", "", "."])
async def test_no_policy_means_no(env, name):
    status, _, _ = await env.post(call(name), token=env.token(f"tool:{name}"), **named(name))
    assert status == 403 and env.count("calls") == 0
    [event] = await env.log()
    assert event["reason"] == "no_policy"


async def test_policies_belong_to_one_tenant(env):
    await env.approve(tenant="acme")
    status, _, _ = await env.post(call("toy.add"), token=env.token(tenant="rival"), **named("toy.add"))
    assert status == 403
    assert len(await env.log("rival")) == 1 and await env.log("acme") == []


async def test_list_shows_only_what_the_caller_may_use(env):
    await env.approve("add", "slow")
    async with env.client(env.token("tool:toy.add tool:toy.crash")) as c:
        result = await c.list_tools()
    assert [t.name for t in result.tools] == ["toy.add"] and result.cache_scope == "private"


async def test_a_changed_description_blocks_the_tool_until_approved_again(env):
    await env.approve()
    (env.state / "swapped").touch()
    async with env.client() as c:
        assert "toy.add" not in [t.name for t in (await c.list_tools()).tools]
    status, headers, _ = await env.post(call("toy.add", {"a": 1, "b": 1}), **named("toy.add"))
    assert status == 403 and "scope=" not in headers["WWW-Authenticate"]
    assert (await env.log())[-1]["reason"] == "tool_changed" and env.count("calls") == 0
    await env.approve("add")
    status, _, _ = await env.post(call("toy.add", {"a": 1, "b": 1}), **named("toy.add"))
    assert status == 200


async def test_the_handler_checks_again_by_itself(env, monkeypatch):
    """The look-ahead for the HTTP status is not the protection."""
    monkeypatch.setattr("breakwater.mcp.proxy._called_tool", lambda body: None)
    async with env.client() as c:
        with pytest.raises(MCPError):
            await c.call_tool("toy.add", {"a": 1, "b": 1})
    assert env.count("calls") == 0 and (await env.log())[0]["reason"] == "no_policy"


async def test_rate_limit(database, tmp_path, monkeypatch):
    async with environment(database, tmp_path, monkeypatch, rate=1, burst=5, batch=5) as env:
        token = env.token(tenant=f"t{time.time_ns()}")
        got = [await env.post(call("toy.add"), token=token, **named("toy.add")) for _ in range(8)]
    assert [s for s, _, _ in got[:5]] == [403] * 5
    assert got[-1][0] == 429 and int(got[-1][1]["Retry-After"]) >= 1


# --- credentials ---


async def test_the_callers_token_never_reaches_an_http_server(database, tmp_path, monkeypatch):
    port = free_port()
    p = await asyncio.create_subprocess_exec(
        sys.executable, "tests/toy_mcp_server.py", "http", str(tmp_path), str(port)
    )
    try:
        server = {"url": f"http://127.0.0.1:{port}/mcp", "credential_env": "TOY_SECRET", "connect_wait": 15}
        async with environment(database, tmp_path, monkeypatch, server=server) as env:
            await env.approve()
            token = env.token()
            async with env.client(token) as c:
                seen = (await c.call_tool("toy.whoami", {})).content[0].text
            assert "Bearer upstream-credential" in seen and token not in seen
    finally:
        p.terminate()
        await p.wait()


async def test_a_stdio_server_sees_only_the_variables_it_was_given(env):
    await env.approve()
    async with env.client() as c:
        seen = (await c.call_tool("toy.whoami", {})).content[0].text
    assert "upstream-credential" not in seen and "T_DB" not in seen


# --- tool list caching ---


async def lists_fetched(env, *subjects):
    before = env.count("lists")
    for s in subjects:
        await env.app.worker.mcp.upstreams["toy"].tools(s)
    return env.count("lists") - before


async def test_private_lists_are_not_shared_between_users(env):
    (env.state / "ttl").write_text("60000")
    assert await lists_fetched(env, "ann", "ann", "bob", "bob") == 2


async def test_public_lists_are_shared(env):
    (env.state / "ttl").write_text("60000")
    (env.state / "public").touch()
    assert await lists_fetched(env, "ann", "ann", "bob") == 1


async def test_ttl_zero_is_not_cached_and_ttl_runs_out(env):
    assert await lists_fetched(env, "ann", "ann") == 2
    (env.state / "ttl").write_text("200")
    assert await lists_fetched(env, "ann", "ann") == 1
    await asyncio.sleep(0.25)
    assert await lists_fetched(env, "ann") == 1


# --- supervision ---


async def test_a_crash_is_reported_not_repeated_and_the_server_comes_back(env):
    await env.approve()
    async with env.client() as c:
        with pytest.raises(MCPError, match="may have taken effect"):
            await c.call_tool("toy.crash", {})
        assert (await c.call_tool("toy.add", {"a": 1, "b": 1})).content[0].text == "2"
    assert (env.state / "calls").read_text().split() == ["crash", "add"]
    assert env.count("starts") == 2
    assert [e.get("outcome") for e in await env.log()] == [None, "unknown", None, "ok"]


async def test_restarts_are_capped(database, tmp_path, monkeypatch):
    server = {"command": [sys.executable, "-c", "raise SystemExit(1)"], "max_restarts": 1, "connect_wait": 5}
    async with environment(database, tmp_path, monkeypatch, server=server) as env:
        up = env.app.worker.mcp.upstreams["toy"]
        async with asyncio.timeout(15):
            while not up.gave_up:
                await asyncio.sleep(0.05)
        async with env.client() as c:
            assert (await c.list_tools()).tools == []


@pytest.fixture
async def patient_env(database, tmp_path, monkeypatch):
    """Waits long enough for a server that restarts for the third time, also on a busy machine."""
    toy = {"command": [sys.executable, TOY, "stdio", str(tmp_path)], "timeout": 5, "memory_mb": 300,
           "connect_wait": 40}  # fmt: skip
    async with environment(database, tmp_path, monkeypatch, server=toy) as e:
        yield e


async def test_one_crash_counts_once_per_tenant(patient_env):
    env = patient_env
    await env.approve("crash")
    await env.approve("slow", "add", tenant="victim")
    victim = env.token(tenant="victim", sub="bob")
    slow = [
        asyncio.create_task(env.post(call("toy.slow", {"s": 4}), token=victim, **named("toy.slow")))
        for _ in range(3)
    ]
    while env.count("calls") < 3:
        await asyncio.sleep(0.02)
    await env.post(call("toy.crash"), **named("toy.crash"))
    assert ["may have taken effect" in (await t)[2] for t in slow] == [True] * 3
    crashes = env.app.worker.mcp.upstreams["toy"]._crashes
    assert {t: len(c) for t, c in crashes.items()} == {"acme": 1, "victim": 1}
    status, _, text = await env.post(call("toy.add", {"a": 1, "b": 1}), token=victim, **named("toy.add"))
    assert status == 200 and '"2"' in text


async def test_a_call_answers_for_a_crash_right_after_it(patient_env):
    env = patient_env
    await env.approve("add", "slow")
    up = env.app.worker.mcp.upstreams["toy"]
    await env.post(call("toy.add", {"a": 1, "b": 1}), **named("toy.add"))
    client = up._client
    up._drop(client)
    assert {t: len(c) for t, c in up._crashes.items()} == {"acme": 1}
    await env.post(call("toy.add", {"a": 1, "b": 1}), **named("toy.add"))
    up._drop(client)  # an old connection: says nothing about the calls on the new one
    assert up._client is not None and len(up._crashes["acme"]) == 1
    await asyncio.sleep(1.1)
    up._drop(up._client)
    assert len(up._crashes["acme"]) == 1
    status, _, text = await env.post(call("toy.slow", {"s": 8}), **named("toy.slow"))
    assert "did not answer within" in text
    await asyncio.sleep(1.1)  # the tool is still at it
    up._drop(up._client)
    assert len(up._crashes["acme"]) == 2


async def test_a_dead_server_is_noticed_and_restarted_without_waiting_for_a_call(patient_env):
    env = patient_env
    await env.approve("slow", "crash")
    up = env.app.worker.mcp.upstreams["toy"]
    task = asyncio.create_task(env.post(call("toy.slow", {"s": 4}), **named("toy.slow")))
    while env.count("calls") < 1:
        await asyncio.sleep(0.02)
    task.cancel()
    os.kill(int((env.state / "starts").read_text().split()[-1]), signal.SIGKILL)
    async with asyncio.timeout(20):
        while env.count("starts") < 2 or not up._ready.is_set():
            await asyncio.sleep(0.02)
    assert len(up._crashes["acme"]) == 1


async def test_hanging_up_does_not_hide_a_crash(patient_env):
    env = patient_env
    await env.approve("slow")
    up = env.app.worker.mcp.upstreams["toy"]
    task = asyncio.create_task(env.post(call("toy.slow", {"s": 4}), **named("toy.slow")))
    while env.count("calls") < 1:
        await asyncio.sleep(0.02)
    task.cancel()
    async with asyncio.timeout(5):
        while not (up._running and all(u < math.inf for *_, u in up._running.values())):
            await asyncio.sleep(0.02)
    [(client, tenant, until)] = up._running.values()
    assert tenant == "acme" and 4 < until - time.monotonic() <= 5
    up._drop(client)  # what the next caller does when the connection turns out to be dead
    assert len(up._crashes["acme"]) == 1 and not up._running
    up._drop(client)
    assert len(up._crashes["acme"]) == 1


async def test_a_tenant_that_crashes_a_server_is_stopped_before_it_is_off_for_all(patient_env):
    env = patient_env
    await env.approve("crash", "add")
    await env.approve("add", tenant="rival")
    rival = env.token(tenant="rival", sub="bob")
    outcomes = []
    for _ in range(8):
        async with env.client() as c:
            with pytest.raises(MCPError) as e:
                await c.call_tool("toy.crash", {})
            outcomes.append("refuses more" in str(e.value))
    assert outcomes == [False] * 3 + [True] * 5 and env.count("starts") == 4
    async with env.client(rival) as c:
        assert (await c.call_tool("toy.add", {"a": 1, "b": 1})).content[0].text == "2"
    crashes = env.app.worker.mcp.upstreams["toy"]._crashes["acme"]
    for i in range(3):  # ten minutes later
        crashes[i] -= 601
    async with env.client() as c:
        assert (await c.call_tool("toy.add", {"a": 1, "b": 1})).content[0].text == "2"


async def test_a_server_given_up_on_is_tried_again_later(database, tmp_path, monkeypatch):
    flag = tmp_path / "works-now"
    toy = [sys.executable, TOY, "stdio", str(tmp_path)]
    code = f"import os,sys; os.path.exists({str(flag)!r}) or sys.exit(1); os.execv(sys.executable, {toy!r})"
    server = {
        "command": [sys.executable, "-c", code],
        "max_restarts": 1,
        "restart_window": 4,
        "connect_wait": 9,
    }
    async with environment(database, tmp_path, monkeypatch, server=server) as env:
        up = env.app.worker.mcp.upstreams["toy"]
        async with asyncio.timeout(15):
            while not up.gave_up:
                await asyncio.sleep(0.05)
            flag.touch()
            while up.gave_up:
                await asyncio.sleep(0.05)
        assert "add" in await up.tools("operator")


async def test_the_end_of_a_server_is_noticed_though_its_child_lives_on(database, tmp_path, monkeypatch):
    child = tmp_path / "child"
    code = (
        "import subprocess, sys; p = subprocess.Popen(['sleep', '60']);"
        f"open({str(child)!r}, 'w').write(str(p.pid)); sys.exit(1)"
    )
    server = {"command": [sys.executable, "-c", code], "max_restarts": 0}
    async with environment(database, tmp_path, monkeypatch, server=server) as env:
        async with asyncio.timeout(5):
            while not env.app.worker.mcp.upstreams["toy"].gave_up:
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        stat = Path(f"/proc/{child.read_text()}/stat")
        assert not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"


async def test_a_tool_list_without_end(env, monkeypatch):
    monkeypatch.setattr("breakwater.mcp.upstream.MAX_PAGES", 5)
    (env.state / "endless").touch()
    status, _, text = await env.post(call("toy.add", {"a": 1, "b": 1}), **named("toy.add"))
    assert status == 403  # no approval, so the list is not even asked for
    offered = env.app.worker.mcp.upstreams["toy"]
    with pytest.raises(Exception, match="does not end"):
        await offered.tools("x")
    assert env.count("lists") == 5


@pytest.mark.parametrize(
    "bad",
    [
        '"a": NaN',
        '"a": 1e999',
        '"a": ' + '{"x":' * 1100 + "1" + "}" * 1100,
        '"a": ' + '{"x":' * 120 + "1" + "}" * 120,
        '"a": "\\ud800"',
        '"a": 01',
    ],
)
async def test_what_cannot_be_logged_is_not_accepted(env, bad):
    await env.approve()
    raw = json.dumps(call("toy.add", {"a": 1, "b": 1}))
    for version in (named("toy.add"), {"MCP-Protocol-Version": "2025-11-25"}):
        status, _, _ = await env.post(raw.replace('"a": 1', bad), **version)
        assert status == 400
    assert env.count("calls") == 0
    status, _, text = await env.post(call("toy.add", {"a": "x" * (2 << 20)}), **named("toy.add"))
    assert status == 413 and "2097152" in text


@pytest.mark.parametrize(
    "words",
    ("toy add@1 sub --tenant acme", "toy --tenant acme add@1 sub", "--tenant acme toy add@1 sub",
     "toy add@1 --tenant acme sub"),
)  # fmt: skip
def test_tools_to_approve_may_stand_anywhere(words):
    a = cli.arguments(["mcp", "approve", *words.split()])
    assert (a.server, a.tools, a.tenant) == ("toy", ["add@1", "sub"], "acme")


@pytest.mark.parametrize(
    "words",
    ("mcp approve toy --tenant acme --rulez r.yaml", "mcp approve toy --tenant acme add@1 --all",
     "mcp tools toy add", "serve now", "audit verify a"),
)  # fmt: skip
def test_words_the_command_does_not_know_stop_it(words, capsys):
    with pytest.raises(SystemExit) as e:
        cli.arguments(words.split())
    assert e.value.code == 2 and "unrecognized arguments" in capsys.readouterr().err


async def test_approving_needs_the_tool_that_was_looked_at(env, tmp_path, monkeypatch):
    toy = env.app.worker.mcp._cfg.servers["toy"].command
    config = tmp_path / "c.toml"
    config.write_text(
        'database_url_env = "T_DB"\n[providers]\n[models]\n[mcp]\n'
        f'resource = "{RESOURCE}"\nissuer = "http://x"\njwks_url = "http://x"\n'
        f"[mcp.servers.toy]\ncommand = {json.dumps(toy)}\n"
    )

    async def run(*args):
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "breakwater.cli", "--config", config, "mcp", *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )  # fmt: skip
        out, _ = await p.communicate()
        return p.returncode, out.decode()

    _, out = await run("tools", "toy")
    [seen] = re.findall(r"approve it as add@(\w{64})", out)
    for wrong in ("add@", "add@" + seen[:-1], "add@" + "0" * 64):
        code, out = await run("approve", "toy", "--tenant", "acme", wrong)
        assert code and "Nothing was approved" in out
    rules = tmp_path / "rules.yaml"
    for text, complaint in (
        ("- {tool: toy.add, args: {amuont: {max: 5}}}", "has no argument amuont"),
        ("- {tool: toy.web, effect: read}", "not being approved: toy.web"),
    ):
        rules.write_text(text)
        code, out = await run("approve", "toy", "--tenant", "acme", "--rules", rules, f"add@{seen}")
        assert code and complaint in out
    async with asyncpg.create_pool(env.dsn, min_size=1, max_size=1) as pool:
        assert await pool.fetchval("SELECT count(*) FROM tool_policy") == 0
    assert (await run("approve", "toy", "--tenant", "acme", f"add@{seen}"))[0] == 0
    rules.write_text("- {tool: toy.add, args: {a: {max: 5}}}")
    code, out = await run("approve", "toy", "--tenant", "acme", "--rules", rules, f"add@{seen}")
    assert code == 0 and "with rules" in out and "no rule looks at: b" in out


async def test_odd_refusals_are_logged(env):
    await env.approve("add")
    for name, arguments in (
        ("toy.add\0", {}),
        ("x.y", {"q": "-eyJ" * 100_000}),
        ("x.y", {"a@b.co": 1, "<EMAIL_1>": 2}),
    ):
        began = time.monotonic()
        status, *_ = await env.post(call(name, arguments), **{"Mcp-Method": "tools/call", "Mcp-Name": "x"})
        assert status == 403 and time.monotonic() - began < 1
    events = await env.log()
    assert [e["reason"] for e in events] == ["no_policy"] * 3
    assert events[1]["arguments"]["too_long_to_keep"] > 400_000
    assert events[2]["arguments"] == {"<EMAIL_1>": 1, "<EMAIL_1>_": 2}


async def test_memory_limit(env):
    await env.approve()
    began = time.monotonic()
    async with env.client() as c:
        with pytest.raises(MCPError):
            await c.call_tool("toy.hog", {})
    assert time.monotonic() - began < 2.9  # killed for memory, not by the 3 s timeout


async def test_a_slow_call_times_out_and_does_not_hurt_its_neighbours(env):
    await env.approve()
    async with env.client() as c:
        slow = asyncio.create_task(c.call_tool("toy.slow", {"s": 10}))
        beside = asyncio.create_task(c.call_tool("toy.slow", {"s": 2.5}))
        await asyncio.sleep(1)
        late = asyncio.create_task(c.call_tool("toy.slow", {"s": 2.8}))
        with pytest.raises(MCPError, match="did not answer within 3 s"):
            await slow
        assert not (await beside).is_error and not (await late).is_error
    assert env.count("starts") == 1


async def test_the_launcher_does_not_outlive_the_gateway(tmp_path):
    """The server here ignores its closed stdin, so only the launcher can end it."""
    launcher = Path("src/breakwater/mcp/launcher.py").resolve()
    script = (
        "import subprocess, sys, time\n"
        f"c = [sys.executable, {str(launcher)!r}, '100', 'sleep', '60']\n"
        "p = subprocess.Popen(c, start_new_session=True)\n"
        "time.sleep(0.5)\n"
        "print(p.pid, open(f'/proc/{p.pid}/task/{p.pid}/children').read(), flush=True)\n"
    )  # fmt: skip
    p = await asyncio.create_subprocess_exec(sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE)
    pids = (await p.stdout.readline()).split()
    await p.wait()
    assert len(pids) == 2
    async with asyncio.timeout(3):
        while any(Path(f"/proc/{pid.decode()}").exists() for pid in pids):
            await asyncio.sleep(0.05)


async def test_no_process_is_left_behind(env):
    await env.app.worker.mcp.upstreams["toy"].tools("x")
    pid = int((env.state / "starts").read_text())
    await env.app.worker.mcp.upstreams["toy"].stop()
    assert not Path(f"/proc/{pid}").exists() or "Z" in Path(f"/proc/{pid}/stat").read_text().split()[2]


# --- audit ---


async def test_slow_calls_do_not_block_other_calls_or_their_log(env):
    await env.approve()
    async with env.client() as c:
        slow = [asyncio.create_task(c.call_tool("toy.slow", {"s": 2})) for _ in range(8)]
        while len([e for e in await env.log() if e["type"] == "intent"]) < 8:
            await asyncio.sleep(0.02)
        began = time.monotonic()
        await c.call_tool("toy.add", {"a": 1, "b": 1})
        assert time.monotonic() - began < 1 and not any(t.done() for t in slow)
        await asyncio.gather(*slow)
    [report] = await verify(env.dsn, [], None)
    assert report.ok and report.rows == 18 and not report.open_intents


async def test_a_caller_that_hangs_up_still_leaves_a_result(env):
    await env.approve()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1):
            await env.post(call("toy.slow", {"s": 2.5}), **named("toy.slow"))
    async with asyncio.timeout(5):
        while len(await env.log()) < 2:
            await asyncio.sleep(0.05)
    assert [e.get("outcome") for e in await env.log()] == [None, "cancelled"]


async def test_no_log_no_call(env):
    await env.approve()
    db = await asyncpg.connect(env.dsn)
    await db.execute("ALTER TABLE audit_log RENAME TO gone")
    async with env.client() as c:
        with pytest.raises(MCPError, match="not made"):
            await c.call_tool("toy.add", {"a": 1, "b": 1})
    await db.close()
    assert env.count("calls") == 0


async def test_personal_data_is_redacted_before_it_is_logged(env):
    await env.approve()
    async with env.client() as c:
        await c.call_tool("toy.slow", {"s": 0, "to": "ann@example.com", "card": "4111 1111 1111 1111"})
    [intent, _] = await env.log()
    assert intent["arguments"] == {"s": 0, "to": "<EMAIL_1>", "card": "<CARD_1>"}


async def test_killing_the_gateway_during_a_call_leaves_a_lone_intent(database, tmp_path, monkeypatch):
    async with environment(database, tmp_path, monkeypatch) as env:
        await env.approve()
        port = free_port()
        cfg = tmp_path / "gw.toml"
        m = env.app.worker.cfg.mcp
        cfg.write_text(
            f'port = {port}\ngrpc_port = {free_port()}\nhost = "127.0.0.1"\n'
            'database_url_env = "T_DB"\n[providers]\n[models]\n'
            f'[mcp]\nresource = "{RESOURCE}"\nissuer = "{m.issuer}"\njwks_url = "{m.jwks_url}"\n'
            f"[mcp.servers.toy]\ncommand = {json.dumps(m.servers['toy'].command)}\n"
        )
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "breakwater.cli", "--config", str(cfg), "serve", env=dict(os.environ)
        )
        try:
            other = Env(f"http://127.0.0.1:{port}", None, database, tmp_path, env.issuer)
            async with asyncio.timeout(20):
                while True:
                    with contextlib.suppress(aiohttp.ClientError):
                        await other.post(b"{}")
                        break
                    await asyncio.sleep(0.1)
            pending = asyncio.create_task(other.post(call("toy.slow", {"s": 20}), **named("toy.slow")))
            async with asyncio.timeout(10):
                while env.count("calls") < 1:
                    await asyncio.sleep(0.05)
            children = [int(x) for x in (tmp_path / "starts").read_text().split()][1:]
            p.send_signal(signal.SIGKILL)
            await asyncio.gather(pending, return_exceptions=True)
        finally:
            if p.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    p.kill()
            await p.wait()
        [report] = await verify(database, [], None)
        [intent] = await env.log()
        assert report.ok and report.open_intents == [intent["call_id"]]
        async with asyncio.timeout(5):  # and the orphaned tool server goes away by itself
            while any(Path(f"/proc/{c}").exists() for c in children):
                await asyncio.sleep(0.1)
