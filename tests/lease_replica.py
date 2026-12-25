"""One gateway replica as a separate process, for tests/test_limits.py. Reads commands on stdin.

preload      take a lease without spending it
go           ask for tokens as fast as possible; every admission is written with its time
"""

import asyncio
import sys
import time

from redis.asyncio import Redis

from breakwater.limits.lease import LeasedBucket, Limit


async def main() -> None:
    url, key, rate, burst, batch = sys.argv[1], sys.argv[2], *map(int, sys.argv[3:6])
    bucket = LeasedBucket(Redis.from_url(url), key, Limit(rate, burst, batch), adaptive=False)
    for line in iter(sys.stdin.readline, ""):
        if line.strip() == "preload":
            await bucket._top_up()
            print("held", bucket.held(), flush=True)
        else:
            while True:
                wait = await bucket.acquire()
                if wait is None:
                    # One write per admission, so a SIGKILL loses none of them. Then: granted so far.
                    print("ok", time.time(), bucket.granted, flush=True)
                else:
                    await asyncio.sleep(min(wait, 0.02))


asyncio.run(main())
