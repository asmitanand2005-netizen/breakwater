"""Plain SQL migrations, applied in file order, once each."""

from pathlib import Path

import asyncpg

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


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
