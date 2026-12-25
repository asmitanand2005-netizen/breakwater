import asyncio
import os
import secrets
import signal
import sys
import time

import pytest
from redis.asyncio import Redis

from breakwater.limits.lease import LEASE_SECONDS, LeasedBucket, Limit, connect

URL = "redis://127.0.0.1:56379"


@pytest.fixture
async def redis():
    r = Redis.from_url(URL)
    yield r
    await r.aclose()


def key() -> str:
    return f"t{secrets.token_hex(6)}"


async def take_all(bucket: LeasedBucket) -> int:
    n = 0
    while await bucket.acquire() is None:
        n += 1
    return n


async def test_burst_then_refused_with_a_wait(redis):
    b = LeasedBucket(redis, key(), Limit(rate=1, burst=20, batch=10))
    assert 20 <= await take_all(b) <= 21
    assert 0 < await b.acquire() <= 1


async def test_many_callers_at_a_quiet_bucket_all_get_their_token(redis):
    b = LeasedBucket(redis, key(), Limit(rate=1, burst=100, batch=10))
    answers = await asyncio.gather(*(b.acquire() for _ in range(60)))
    assert answers == [None] * 60


async def test_never_holds_more_than_one_batch(redis):
    b = LeasedBucket(redis, key(), Limit(rate=10_000, burst=10_000, batch=50), adaptive=False)
    for _ in range(300):
        assert await b.acquire() is None
        if b._refill:
            await b._refill  # let the top-up land before anything else is spent
        assert b.held() <= 50


async def test_a_quiet_replica_takes_small_leases(redis):
    b = LeasedBucket(redis, key(), Limit(rate=100, burst=100, batch=50))
    await b.acquire()
    await asyncio.sleep(0.05)
    assert b.held() <= 2


async def test_leases_expire_and_are_not_spent_late(redis):
    now = [100.0]
    b = LeasedBucket(redis, key(), Limit(rate=1, burst=10, batch=10), clock=lambda: now[0], adaptive=False)
    assert await b.acquire() is None
    assert b.held() == 9
    now[0] += LEASE_SECONDS
    assert b.held() == 0 and b.expired == 9


async def test_redis_down_spends_what_is_held_and_no_more(redis):
    b = LeasedBucket(redis, key(), Limit(rate=100, burst=100, batch=8), adaptive=False)
    assert await b.acquire() is None
    b._script = LeasedBucket(
        connect("redis://127.0.0.1:1"), "x", Limit(1, 1, 1)
    )._script  # nothing listens there
    began = time.monotonic()
    assert await take_all(b) == 7
    assert await b.acquire() is not None
    assert time.monotonic() - began < 1  # refused at once, not after a series of reconnects


@pytest.mark.parametrize("batch", [1, 10, 50])
async def test_four_replicas_stay_within_the_bound(redis, batch):
    """PLAN.md: preload leases, pause and resume together, crash one mid-run, check every window."""
    rate, burst, replicas = 200, 100, 4
    k = key()
    procs = [
        await asyncio.create_subprocess_exec(
            sys.executable, "tests/lease_replica.py", URL, k, str(rate), str(burst), str(batch),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        ) for _ in range(replicas)
    ]  # fmt: skip
    lines: list[list[list[str]]] = [[] for _ in procs]
    try:
        for p in procs:
            p.stdin.write(b"preload\n")
        for p in procs:
            assert (await p.stdout.readline()).split() == [
                b"held",
                str(min(batch, burst)).encode(),
            ] or batch == 50
        # At batch 50 the four preloads ask for 200 of a burst of 100, so later replicas start empty.
        await asyncio.sleep(burst / rate + 0.1)  # the central bucket is full again: the worst case
        for p in procs:
            os.kill(p.pid, signal.SIGSTOP)
        for p in procs:
            p.stdin.write(b"go\n")
        await asyncio.sleep(0.1)
        for p in procs:
            os.kill(p.pid, signal.SIGCONT)

        async def read(i: int) -> None:
            async for line in procs[i].stdout:
                lines[i].append(line.decode().split())

        readers = [asyncio.create_task(read(i)) for i in range(replicas)]
        await asyncio.sleep(1.5)
        os.kill(procs[0].pid, signal.SIGKILL)
        await asyncio.sleep(2.5)
    finally:
        for p in procs:
            if p.returncode is None:
                p.kill()
        await asyncio.gather(*(p.wait() for p in procs))
    await asyncio.gather(*readers)

    times = sorted(float(t) for one in lines for _, t, _ in one)
    # Short windows: every window that starts at an admission, for several lengths.
    for window in (0.05, 0.2, 1.0):
        most, first = 0, 0
        for last, t in enumerate(times):
            while times[first] < t - window:
                first += 1
            most = max(most, last - first + 1)
        assert most <= burst + rate * window + replicas * batch, (batch, window, most)
    # The crash strands at most one batch: granted to the dead replica, never spent.
    crashed = lines[0]
    assert 0 <= int(crashed[-1][2]) - len(crashed) <= batch
    # Long run: what was there at the start, plus the rate. And the limit is really used, not just kept.
    span = times[-1] - times[0]
    assert len(times) <= burst + replicas * batch + rate * span
    assert len(times) >= 0.85 * rate * span
    print(f"B={batch}: {len(times)} admitted in {span:.2f} s, {len(times) / span:.0f}/s, limit {rate}/s")
