"""Five third-party MCP servers behind a real gateway, with tokens from a real Keycloak.

    bash scripts/mcp_servers.sh && docker compose -f tests/compose.yaml --profile oauth up -d --wait
    python scripts/mcp_e2e.py

Exits 1 if any check fails. Needs the internet: one server is remote, two others fetch example.com.
"""

import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import aiohttp
import asyncpg
import httpx2
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

sys.path.insert(0, str(Path(__file__).parent))
from keycloak_setup import REALM, setup  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TOOLS = (ROOT / ".tools").resolve()
BIN = ROOT / "deploy/mcp-servers/node_modules/.bin"
KEYCLOAK = "http://127.0.0.1:58080"
PG = "postgresql://test:test@127.0.0.1:55432"
PORT = 18200
RESOURCE = f"http://127.0.0.1:{PORT}/mcp"

DBHUB = """
[[sources]]
id = "default"
dsn = "{dsn}"
[[tools]]
name = "execute_sql"
source = "default"
readonly = true
"""

CONFIG = """
host = "127.0.0.1"
port = {port}
grpc_port = {grpc}
workers = 2
[providers]
[models]
[mcp]
resource = "{resource}"
issuer = "{keycloak}/realms/{realm}"
jwks_url = "{keycloak}/realms/{realm}/protocol/openid-connect/certs"
[mcp.servers.files]
command = ["{node}", "{bin}/mcp-server-filesystem", "{files}"]
[mcp.servers.fetch]
command = ["{tools}/mcp-fetch/bin/mcp-server-fetch"]
[mcp.servers.browser]
command = ["{node}", "{bin}/playwright-mcp", "--headless", "--isolated", "--executable-path", "{chrome}"]
env = ["PLAYWRIGHT_BROWSERS_PATH", "LD_LIBRARY_PATH"]
memory_mb = 1500
[mcp.servers.db]
command = ["{node}", "{bin}/dbhub", "--transport", "stdio", "--config", "{dbhub}"]
[mcp.servers.learn]
url = "https://learn.microsoft.com/api/mcp"
"""

failures = 0


def check(what: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += not ok
    print(f"{'ok    ' if ok else 'FAILED'} {what}{'  | ' + ' '.join(detail.split())[:110] if detail else ''}")


def cli(config: Path, *args: str) -> str:
    r = subprocess.run(
        [sys.executable, "-m", "breakwater.cli", "--config", config, *args], capture_output=True, text=True
    )
    if r.returncode:
        raise SystemExit(f"{args}: {r.stdout}{r.stderr[-2000:]}")
    return r.stdout


async def token(secret: str, scopes: list[str]) -> str:
    form = {"grant_type": "client_credentials", "client_id": "agent", "client_secret": secret,
            "scope": " ".join(scopes)}  # fmt: skip
    url = f"{KEYCLOAK}/realms/{REALM}/protocol/openid-connect/token"
    async with aiohttp.ClientSession() as http, http.post(url, data=form) as r:
        body = await r.json()
        assert r.status == 200, body
        return body["access_token"]


@contextlib.asynccontextmanager
async def client(access: str, **kw):
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {access}"}, timeout=60)
    async with Client(streamable_http_client(RESOURCE, http_client=http), cache=None, **kw) as c:
        yield c


async def raw(access: str, name: str) -> tuple[int, str]:
    """The HTTP status, which the client hides."""
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "e2e", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {}}  # fmt: skip
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "_meta": meta}}
    headers = {"Authorization": f"Bearer {access}", "MCP-Protocol-Version": "2026-07-28", "Mcp-Name": name,
               "Mcp-Method": "tools/call", "Accept": "application/json, text/event-stream"}  # fmt: skip
    async with aiohttp.ClientSession() as http, http.post(RESOURCE, json=body, headers=headers) as r:
        return r.status, r.headers.get("WWW-Authenticate", "")


async def answering(url: str, seconds: float) -> None:
    async with aiohttp.ClientSession() as http, asyncio.timeout(seconds):
        while True:
            with contextlib.suppress(aiohttp.ClientError):
                async with http.get(url) as r:
                    if r.status < 500:
                        return
            await asyncio.sleep(0.2)


async def main() -> None:
    # `docker compose up --wait` does not wait for Keycloak: its image has nothing to check its health with.
    await answering(f"{KEYCLOAK}/realms/master", 180)
    name = f"e2e_{secrets.token_hex(4)}"
    admin = await asyncpg.connect(f"{PG}/test")
    await admin.execute(f"CREATE DATABASE {name}")
    with tempfile.TemporaryDirectory() as tmp:
        files = Path(tmp) / "files"
        files.mkdir()
        (files / "note.txt").write_text("written before the test")
        os.environ |= {
            "DATABASE_URL": f"{PG}/{name}",
            "REDIS_URL": "redis://127.0.0.1:56379",

            "LD_LIBRARY_PATH": f"{TOOLS}/syslib/usr/lib/x86_64-linux-gnu",
        }  # fmt: skip
        config, dbhub = Path(tmp) / "gateway.toml", Path(tmp) / "dbhub.toml"
        dbhub.write_text(DBHUB.format(dsn=f"{PG}/{name}?sslmode=disable"))
        chrome = next(TOOLS.glob("browsers/chromium_headless_shell-*/*/chrome-headless-shell"))
        config.write_text(CONFIG.format(
            port=PORT, grpc=PORT + 1, resource=RESOURCE, keycloak=KEYCLOAK, realm=REALM, bin=BIN, files=files,
            dbhub=dbhub, chrome=chrome, tools=TOOLS, node=TOOLS / "node/bin/node",
        ))  # fmt: skip
        cli(config, "migrate")
        servers = ["files", "fetch", "browser", "db", "learn"]
        approved = "".join(
            await asyncio.gather(
                *(asyncio.to_thread(cli, config, "mcp", "approve", s, "--tenant", "acme") for s in servers)
            )
        )
        scopes = re.findall(r"^approved .*, scope (\S+), (?:with|no) rules$", approved, re.M)
        assert len(scopes) == len(approved.splitlines()), approved
        print(f"approved {len(scopes)} tools of {len(servers)} servers")
        secret = await setup(KEYCLOAK, "test-only", "agent", "acme", RESOURCE, scopes)
        gateway = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "breakwater.cli", "--config", config, "serve"], start_new_session=True
        )
        try:
            await run(files, secret, scopes)
        finally:
            gateway.terminate()
            gateway.wait(40)
        print(verify := cli(config, "audit", "verify"))
        check("the audit chain verifies", "ok  acme" in verify)
    await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await admin.close()
    if failures:
        raise SystemExit(f"{failures} checks failed")


async def run(files: Path, secret: str, scopes: list[str]) -> None:
    await answering(f"http://127.0.0.1:{PORT}/health", 60)
    access = await token(secret, scopes)
    claims = json.loads(base64.urlsafe_b64decode(access.split(".")[1] + "=="))
    check("Keycloak's token names this gateway and tenant", claims["tenant"] == "acme", str(claims["aud"]))
    db = await asyncpg.connect(os.environ["DATABASE_URL"])
    for mode in ("auto", "legacy"):
        async with client(access, mode=mode) as c:
            listed = {t.name: t for t in (await c.list_tools()).tools}
            check(
                f"[{mode}] all approved tools listed, protocol {c.protocol_version}",
                len(listed) == len(scopes),
            )

            async def call(tool: str, args: dict, expect: str, c: Client = c, mode: str = mode) -> None:
                try:
                    r = await c.call_tool(tool, args)
                    text = " ".join(getattr(x, "text", "") for x in r.content)
                    check(f"[{mode}] {tool}", expect in text and not r.is_error, text)
                except MCPError as e:
                    check(f"[{mode}] {tool}", False, str(e))

            target = str(files / f"{mode}.txt")
            await call("files.write_file", {"path": target, "content": "hello"}, "Successfully")
            await call("files.read_text_file", {"path": target}, "hello")
            await call("fetch.fetch", {"url": "https://example.com"}, "documentation")
            await call("browser.browser_navigate", {"url": "https://example.com"}, "Example Domain")
            await call("db.execute_sql", {"sql": "SELECT count(*) AS n FROM tool_policy"}, str(len(scopes)))
            query = {"query": "azure blob storage"}
            await call("learn.microsoft_docs_search", query, "torage")
            r = await c.call_tool("db.execute_sql", {"sql": "DELETE FROM tool_policy"})
            left = await db.fetchval("SELECT count(*) FROM tool_policy")
            check(f"[{mode}] the database server refuses a write", r.is_error and left == len(scopes))
            check(f"[{mode}] the file is really there", (files / f"{mode}.txt").read_text() == "hello")
    rows = await db.fetch("SELECT event FROM audit_log ORDER BY sequence")
    kinds = [json.loads(r["event"])["type"] for r in rows]
    check("every call left an intent and a result", kinds.count("intent") == kinds.count("result") == 14)

    few = await token(secret, ["tool:fetch.fetch"])
    status, challenge = await raw(few, "files.write_file")
    check(
        "a token without the scope gets 403", status == 403 and "insufficient_scope" in challenge, challenge
    )
    last = json.loads(await db.fetchval("SELECT event FROM audit_log ORDER BY sequence DESC LIMIT 1"))
    check("and the refusal is logged", (last["type"], last.get("reason")) == ("refusal", "missing_scope"))
    async with client(few) as c:
        names = [t.name for t in (await c.list_tools()).tools]
        check("and it sees only its own tool", names == ["fetch.fetch"], str(names))
    await setup(KEYCLOAK, "test-only", "other", "acme", "http://other.test/mcp", [])
    await db.close()


asyncio.run(main())
