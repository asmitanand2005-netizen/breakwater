"""Usage rows, written to PostgreSQL in batches so no request waits for the database."""

import asyncio
import contextlib
import logging
from typing import NamedTuple

import asyncpg

log = logging.getLogger("breakwater.usage")

FLUSH_SECONDS = 1.0
MAX_QUEUED = 100_000


class UsageRow(NamedTuple):
    request_id: str
    tenant: str
    model: str
    provider: str | None
    tokens_in: int
    tokens_out: int
    cost: float
    overhead_ms: float | None
    status: str
    stream: bool


class UsageWriter:
    """Up to FLUSH_SECONDS of rows are lost if the process is killed. Billing-grade needs more than this."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool
        self._rows: list[UsageRow] = []
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    def add(self, row: UsageRow) -> None:
        if len(self._rows) >= MAX_QUEUED:  # database down for a long time: bound the memory
            self.dropped += 1
            return
        self._rows.append(row)

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            await self.flush()

    async def flush(self) -> None:
        if not self._rows:
            return
        rows, self._rows = self._rows, []
        try:
            async with self._pool.acquire() as db:
                await db.copy_records_to_table("usage", records=rows, columns=UsageRow._fields)
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError) as e:
            log.warning("usage flush failed, will retry %d rows: %r", len(rows), e)
            self._rows = (rows + self._rows)[:MAX_QUEUED]

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.flush()
        if self.dropped or self._rows:
            log.error("usage rows lost: %d", self.dropped + len(self._rows))
