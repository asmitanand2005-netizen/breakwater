"""Usage rows, written to PostgreSQL in batches so no request waits for the database."""

import asyncio
import contextlib
import logging
from typing import Any, NamedTuple

import asyncpg

log = logging.getLogger("breakwater.usage")

FLUSH_SECONDS = 1.0
MAX_QUEUED = 100_000
CLOSE_SECONDS = 10.0
# The row itself is at fault. Anything else (no connection, read-only after a failover, disk full, no table)
# can pass, so the rows wait.
REFUSED = (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError, ValueError, TypeError, OverflowError)


class UsageRow(NamedTuple):
    request_id: str
    tenant: str
    model: str
    provider: str | None
    tokens_in: int
    tokens_out: int
    estimated: bool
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
        self._stop = asyncio.Event()
        self.dropped = 0

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    def add(self, row: UsageRow) -> None:
        if len(self._rows) >= MAX_QUEUED:  # database down for a long time: bound the memory
            self.dropped += 1
            return
        self._rows.append(row)

    async def _loop(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), FLUSH_SECONDS)
            await self.flush()

    async def flush(self) -> None:
        """Rows leave the queue only once they are stored, so an interrupted flush loses none."""
        rows = self._rows[:]
        if not rows:
            return
        try:
            async with self._pool.acquire(timeout=5) as db:
                try:
                    await db.copy_records_to_table("usage", records=rows, columns=UsageRow._fields)
                except REFUSED as e:
                    # One value PostgreSQL will not take fails the whole batch. Find it and drop only that.
                    log.warning("a batch of %d usage rows was refused, storing one by one: %r", len(rows), e)
                    return await self._one_by_one(db, len(rows))
                del self._rows[: len(rows)]  # at once: giving the connection back can still fail
        except Exception as e:
            log.warning("usage flush failed, will retry %d rows: %r", len(self._rows), e)

    async def _one_by_one(self, db: Any, count: int) -> None:
        for _ in range(count):
            row = self._rows[0]
            try:
                await db.copy_records_to_table("usage", records=[row], columns=UsageRow._fields)
            except REFUSED as e:
                self.dropped += 1
                log.error("usage row of request %s dropped: %r", row.request_id, e)
            del self._rows[0]

    async def close(self) -> None:
        self._stop.set()
        last = asyncio.create_task(self._last_flushes())
        # Not asyncio.timeout: with a silent database, cancelling a query can hang as well.
        done, _ = await asyncio.wait({last}, timeout=CLOSE_SECONDS)
        if not done:
            last.cancel()
            log.error("the database did not take the last usage rows in %g s", CLOSE_SECONDS)
        if self.dropped or self._rows:
            log.error("usage rows lost: %d", self.dropped + len(self._rows))

    async def _last_flushes(self) -> None:
        if self._task:
            await self._task
        left = -1
        while self._rows and len(self._rows) != left:  # rows can arrive during the last flush
            left = len(self._rows)
            await self.flush()
