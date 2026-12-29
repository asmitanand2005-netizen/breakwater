"""Breakwater, an LLM and MCP gateway."""

import argparse
import asyncio
import os
import resource
import sys
from typing import Any

import asyncpg
import msgspec

from breakwater import db
from breakwater.authz.keys import create_key
from breakwater.config import Config, load


def write_keys(prefix: str) -> None:
    from breakwater.audit.anchor import new_key_pair

    private, public = new_key_pair()
    fd = os.open(f"{prefix}.pem", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(private)
    with open(f"{prefix}.pub.pem", "xb") as f:
        f.write(public)


def serve(config: str) -> None:
    import uvicorn

    os.environ["BREAKWATER_CONFIG"] = config
    cfg = load(config)
    # Every request holds two sockets. The usual soft limit of 1,024 files is too low for that.
    _, most = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (most, most))
    uvicorn.run(
        "breakwater.app:create", factory=True, host=cfg.host, port=cfg.port, workers=cfg.workers,
        loop="uvloop", http="httptools", access_log=False, log_level="warning", lifespan="on",
        timeout_graceful_shutdown=30,
    )  # fmt: skip


async def new_key(dsn: str, tenant: str, label: str) -> str:
    async with asyncpg.create_pool(dsn, min_size=1, max_size=1) as pool:
        return await create_key(pool, tenant, label)


async def offered_tools(cfg: Config, server: str) -> dict[str, Any]:
    from breakwater.mcp.upstream import Upstream

    if not cfg.mcp or server not in cfg.mcp.servers:
        raise SystemExit(f"no mcp server {server!r} in this config")
    upstream = Upstream(server, msgspec.structs.replace(cfg.mcp.servers[server], connect_wait=60))
    upstream.start()
    try:
        return await upstream.tools("operator")
    finally:
        await upstream.stop()


async def mcp_command(cfg: Config, dsn: str, a: argparse.Namespace) -> None:
    from breakwater.authz.policy import Policy, approve
    from breakwater.guard import rules
    from breakwater.mcp.registry import public_name, tool_hash

    tools = await offered_tools(cfg, a.server)
    if a.mcp == "tools":
        for name, tool in sorted(tools.items()):
            print(f"{public_name(a.server, name)}  --  approve it as {name}@{tool_hash(tool).hex()}")
            print(tool.model_dump_json(by_alias=True, exclude_none=True, exclude={"name"}, indent=2))
        return
    names = []
    for wanted in a.tools or sorted(tools):
        n, at, seen = wanted.partition("@")
        if n not in tools:
            raise SystemExit(f"{a.server} does not offer {n}")
        if at and seen != tool_hash(tools[n]).hex():
            raise SystemExit(f"{n} is not what you looked at: read it again. Nothing was approved")
        names.append(n)
    given = rules.load(a.rules) if a.rules else {}
    for n in names:
        if r := given.get(public_name(a.server, n)):
            if wrong := rules.check_against_schema(r, tools[n].input_schema):
                raise SystemExit(f"{r.tool} has no argument {', '.join(wrong)}: nothing was approved")
    known = {public_name(a.server, n) for n in names}
    if stray := [t for t in given if t.startswith(f"{a.server}.") and t not in known]:
        raise SystemExit(f"rules for tools that are not being approved: {', '.join(stray)}")
    conn = await asyncpg.connect(dsn)
    try:
        for n in names:
            full = public_name(a.server, n)
            r = given.get(full)
            policy = Policy(a.server, n, (r and r.scope) or f"tool:{full}", tool_hash(tools[n]), r)
            version = await approve(conn, a.tenant, policy)
            has = "with" if r else "no"
            print(f"approved {full} for {a.tenant}, version {version}, scope {policy.scope}, {has} rules")
            if r and (free := rules.without_rule(r, tools[n].input_schema)):
                print(f"    no rule looks at: {', '.join(free)}")
    finally:
        await conn.close()


async def audit_command(dsn: str, a: argparse.Namespace) -> int:
    from breakwater.audit import anchor, verify

    if a.audit == "publish":
        async with asyncpg.create_pool(dsn, min_size=1, max_size=1) as pool:
            private = anchor.load_private_key(a.key)
            if a.forever:
                await anchor.publish_forever(pool, private, a.clone)
            for x in await anchor.publish(pool, private, a.clone):
                print(f"published {x.chain} at row {x.sequence}: {x.head}")
        return 0
    anchors: list[anchor.Anchor] = []
    key = anchor.load_public_key(a.key) if a.key else None
    if a.clone and key is None:
        print("FAILED: published heads prove nothing without --key, the public key they were signed with")
        return 1
    if a.clone and key:
        try:
            anchors, others = anchor.read_anchors(a.clone, key)
        except ValueError as e:
            print(f"FAILED: {e}")
            return 1
        if others:
            print(f"WARNING: {others} lines in {a.clone} were not signed with this key and are ignored")
        if not anchors:
            print(f"FAILED: there are no published heads in {a.clone}")
            return 1
    reports = await verify.verify(dsn, anchors, key, a.chain)
    if not a.clone:
        print("warning: no published heads given, so a full rewrite of a chain would go unnoticed")
    for r in reports:
        state = "ok" if r.ok else "FAILED"
        print(
            f"{state}  {ascii(r.chain)[1:-1]}: {r.rows} rows read, {r.anchored} covered by a published head"
        )
        if r.problem:
            print(f"    first broken row {r.first_bad}: {r.problem}")
        if r.waiting_minutes > 10:
            waited = f"{r.waiting_minutes:.0f} minutes"
            print(f"    WARNING: row {r.anchored + 1} has waited {waited} for a published head")
        for call_id in r.open_intents:
            print(f"    call {ascii(call_id)[1:-1]} has no result: its outcome is unknown")
    return 0 if all(r.ok for r in reports) else 1


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="breakwater", description=__doc__)
    ap.add_argument("--config", default=os.environ.get("BREAKWATER_CONFIG", "breakwater.toml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the gateway")
    sub.add_parser("migrate", help="create or update the database tables")
    k = sub.add_parser("create-key", help="make an API key and print it once")
    k.add_argument("--tenant", required=True)
    k.add_argument("--label", default="")
    mcp = sub.add_parser("mcp", help="look at and approve tools").add_subparsers(dest="mcp", required=True)
    t = mcp.add_parser("tools", help="show what a server offers; read it before approving")
    t.add_argument("server")
    y = mcp.add_parser("approve", help="allow tools for a tenant, exactly as they are now")
    y.add_argument("server")
    y.add_argument("tools", nargs="*", help="NAME, or NAME@HASH as shown by `mcp tools`. Default: every tool")
    y.add_argument("--tenant", required=True)
    y.add_argument("--rules", help="YAML with rules on arguments, see guard/rules.py")
    audit = sub.add_parser("audit", help="the tamper-evident log").add_subparsers(dest="audit", required=True)
    v = audit.add_parser("verify", help="recompute the chains; names the first broken row")
    v.add_argument("--clone", help="your own clone of the repository with the published heads")
    v.add_argument("--key", help="public key (PEM) the heads are signed with")
    v.add_argument("--chain")
    p = audit.add_parser("publish", help="sign the chain heads and push them")
    p.add_argument("--clone", required=True)
    p.add_argument("--key", required=True, help="private key (PEM)")
    p.add_argument("--forever", action="store_true", help="every five minutes")
    g = audit.add_parser("keygen", help="write PREFIX.pem and PREFIX.pub.pem")
    g.add_argument("prefix")
    a, rest = ap.parse_known_args(argv)
    # In `approve toy --tenant acme NAME`, argparse before Python 3.12.7 fills `tools` with nothing at `toy`
    # and hands NAME back as unknown. Names are taken from there; a mistyped option still stops the command.
    if a.cmd == "mcp" and a.mcp == "approve" and not any(x.startswith("-") for x in rest):
        a.tools = [*a.tools, *rest]
    elif rest:
        ap.error(f"unrecognized arguments: {' '.join(rest)}")
    return a


def main() -> None:
    a = arguments()
    if a.cmd == "audit" and a.audit == "keygen":
        return write_keys(a.prefix)
    if a.cmd == "serve":
        return serve(a.config)
    dsn = load(a.config).database_url
    if not dsn:
        raise SystemExit("this config has no database")
    if a.cmd == "mcp":
        asyncio.run(mcp_command(load(a.config), dsn, a))
    elif a.cmd == "audit":
        sys.exit(asyncio.run(audit_command(dsn, a)))
    elif a.cmd == "migrate":
        print("applied:", ", ".join(asyncio.run(db.migrate(dsn))) or "nothing to do")
    else:
        print(asyncio.run(new_key(dsn, a.tenant, a.label)))


if __name__ == "__main__":
    main()
