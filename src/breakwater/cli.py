"""breakwater serve | migrate | create-key"""

import argparse
import asyncio
import os
import resource

import asyncpg

from breakwater import db
from breakwater.authz.keys import create_key
from breakwater.config import load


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


def main() -> None:
    ap = argparse.ArgumentParser(prog="breakwater", description=__doc__)
    ap.add_argument("--config", default=os.environ.get("BREAKWATER_CONFIG", "breakwater.toml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the gateway")
    sub.add_parser("migrate", help="create or update the database tables")
    k = sub.add_parser("create-key", help="make an API key and print it once")
    k.add_argument("--tenant", required=True)
    k.add_argument("--label", default="")
    a = ap.parse_args()
    if a.cmd == "serve":
        return serve(a.config)
    dsn = load(a.config).database_url
    if not dsn:
        raise SystemExit("this config has no database")
    if a.cmd == "migrate":
        print("applied:", ", ".join(asyncio.run(db.migrate(dsn))) or "nothing to do")
    else:
        print(asyncio.run(new_key(dsn, a.tenant, a.label)))


if __name__ == "__main__":
    main()
