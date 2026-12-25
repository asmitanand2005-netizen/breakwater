"""Plain SQL migrations, applied in file order, once each."""

import asyncio
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import asyncpg

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


TIMEOUT_SECONDS = 5.0
_running: set[asyncio.Future[Any]] = set()


def _finished(work: asyncio.Future[Any]) -> None:
    _running.discard(work)
    if not work.cancelled():
        work.exception()  # seen; the caller has had its answer


async def bounded[T](work: Coroutine[Any, Any, T], seconds: float | None = None) -> T:
    """Gives up in time even if the database is so stuck that cancelling the query hangs as well."""
    task = asyncio.ensure_future(work)
    _running.add(task)
    task.add_done_callback(_finished)
    try:
        done, _ = await asyncio.wait({task}, timeout=TIMEOUT_SECONDS if seconds is None else seconds)
        if not done:
            raise TimeoutError("the database does not answer")
        return task.result()
    finally:
        task.cancel()  # does nothing to a finished one


async def migrate(dsn: str) -> list[str]:
    db = await asyncpg.connect(dsn)
    try:
        async with db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(7262024)")  # one migrator at a time
            await db.execute("CREATE TABLE IF NOT EXISTS schema_migration (name text PRIMARY KEY)")
            done = {r["name"] for r in await db.fetch("SELECT name FROM schema_migration")}
            new = [f for f in sorted(MIGRATIONS.glob("*.sql")) if f.name not in done]
            for f in new:
                await db.execute(f.read_text())
                await db.execute("INSERT INTO schema_migration VALUES ($1)", f.name)
        return [f.name for f in new]
    finally:
        await db.close()
