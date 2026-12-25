"""Token buckets shared through Redis, spent from local memory in leased batches.

The bucket is debited when a batch is granted, not when it is spent. So over any window
    admitted <= burst + rate * window + (batch per replica)
and a crash loses at most one batch per replica and bucket. Tokens are never minted locally: with
Redis down, a replica spends what it already holds until that expires, then refuses.
"""

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

log = logging.getLogger("breakwater.limits")

SCRIPT = (Path(__file__).parent / "lease.lua").read_text()
LEASE_SECONDS = 5.0
REFILL_AT = 0.25  # of the batch
BATCH_COVERS_SECONDS = 1.0  # a quiet replica leases about this much of its own traffic


@dataclass(frozen=True)
class Limit:
    rate: float  # tokens per second, over all replicas
    burst: int
    batch: int  # largest lease, B


def connect(url: str) -> Redis:
    """No retries: a request waits for this, and during an outage it should be refused quickly."""
    return Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1, retry=Retry(NoBackoff(), 0))


class LeasedBucket:
    def __init__(
        self, redis: Redis, key: str, limit: Limit, *, clock: Callable[[], float] = time.monotonic,
        adaptive: bool = True,
    ) -> None:  # fmt: skip
        self._key, self._limit, self._clock, self._adaptive = f"lease:{key}", limit, clock, adaptive
        self._script = redis.register_script(SCRIPT)
        self._leases: deque[list[float]] = deque()  # [tokens, expires at], oldest first
        self._refill: asyncio.Task[bool] | None = None
        self._retry_after = 1.0
        self._spent_rate, self._last_spend = 0.0, clock()
        self.granted = self.spent = self.expired = 0

    def held(self) -> int:
        now = self._clock()
        while self._leases and self._leases[0][1] <= now:
            self.expired += int(self._leases.popleft()[0])
        return int(sum(n for n, _ in self._leases))

    def _batch(self) -> int:
        if not self._adaptive:
            return self._limit.batch
        return max(1, min(self._limit.batch, math.ceil(self._spent_rate * BATCH_COVERS_SECONDS)))

    def _spend(self) -> bool:
        if self.held() == 0:
            return False
        self._leases[0][0] -= 1
        if self._leases[0][0] == 0:
            self._leases.popleft()
        self.spent += 1
        return True

    def _note_demand(self) -> None:
        """Exponentially weighted request rate over about one second."""
        now = self._clock()
        gap, self._last_spend = now - self._last_spend, now
        decay = math.exp(-gap)
        self._spent_rate = self._spent_rate * decay + (1 - decay) / gap if gap > 0 else self._spent_rate + 1

    async def acquire(self) -> float | None:
        """None: go ahead. Otherwise how many seconds to wait before asking again."""
        self._note_demand()
        ok = self._spend()
        while not ok and await self._top_up():
            ok = self._spend()  # others may have spent that lease already, so go round again
        if ok and self.held() <= REFILL_AT * self._batch():
            self._start_refill()  # ahead of need, off the request path
        return None if ok else self._retry_after

    def _start_refill(self) -> asyncio.Task[bool]:
        """One refill at a time per replica and bucket, so what is in flight is never asked for twice."""
        if self._refill is None or self._refill.done():
            self._refill = asyncio.create_task(self._fetch())
        return self._refill

    async def _top_up(self) -> bool:
        """Whether the bucket granted anything."""
        return await asyncio.shield(
            self._start_refill()
        )  # one caller leaving must not cancel it for the rest

    async def _fetch(self) -> bool:
        # Top up to B rather than add B: a second full lease on top of 25% would strand 1.25 B in a crash.
        want = self._batch() - self.held()
        if want <= 0:
            return True
        asked_at = self._clock()  # count the lease from before the call, so it never outlives its term
        try:
            reply: Any = await self._script(
                keys=[self._key], args=[self._limit.rate, self._limit.burst, want]
            )
        except (RedisError, OSError, TimeoutError) as e:
            log.warning("no new lease for %s: %r", self._key, e)
            self._retry_after = 1.0
            return False
        granted, wait_ms = int(reply[0]), int(reply[1])
        self._retry_after = max(wait_ms / 1000, 0.001)
        if granted:
            self.granted += granted
            self._leases.append([granted, asked_at + LEASE_SECONDS])
        return granted > 0
