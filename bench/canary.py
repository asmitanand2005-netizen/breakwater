"""How fast is this machine right now?

Load on the Windows side, battery power and heat do not show in WSL's /proc/stat, but all of them make
the same fixed work take longer. This times that work on the benchmark's CPUs, all at once.
"""

import multiprocessing as mp
import os
import statistics
import time
from pathlib import Path

CPUS = range(2, 12)  # core 0 belongs to the OS
REFERENCE = 39.7  # median of 14 readings on mains with WSL idle, 2026-12-25
MIN_TO_START = 0.8 * REFERENCE
MAX_WAIT_SECONDS = 600


def _spin(cpu: int, start_at: float, seconds: float, out: "mp.Queue[tuple[int, float]]") -> None:
    os.sched_setaffinity(0, {cpu})
    time.sleep(max(0, start_at - time.time()))
    n, x, t0 = 0, 1, time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        for _ in range(2000):
            x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        n += 2000
    out.put((cpu, n / (time.perf_counter() - t0) / 1e6))


def speed(seconds: float = 0.5, rounds: int = 3) -> float:
    """Million loop steps per second, summed over the CPUs; median of a few rounds."""
    totals = []
    for _ in range(rounds):
        out: mp.Queue[tuple[int, float]] = mp.Queue()
        start = time.time() + 0.15
        procs = [mp.Process(target=_spin, args=(c, start, seconds, out)) for c in CPUS]
        for p in procs:
            p.start()
        totals.append(sum(out.get()[1] for _ in procs))
        for p in procs:
            p.join()
    return round(statistics.median(totals), 1)


def on_mains() -> bool | None:
    """None when WSL does not say."""
    for d in Path("/sys/class/power_supply").glob("*"):
        if (d / "type").read_text().strip() == "Mains":
            return (d / "online").read_text().strip() == "1"
    return None


def wait_until_ready() -> dict[str, object]:
    """Wait for mains power and normal speed, at most MAX_WAIT_SECONDS, then go ahead and say so.

    This only decides when to start. A finished run is never thrown out because of a reading.
    """
    began = time.monotonic()
    while True:
        now, mains = speed(), on_mains()
        ready = now >= MIN_TO_START and mains is not False
        waited = round(time.monotonic() - began)
        if ready or waited > MAX_WAIT_SECONDS:
            return {"before": now, "on_mains": mains, "waited_s": waited, "started_unready": not ready}
        time.sleep(10)


if __name__ == "__main__":
    print("mains:", on_mains())
    for _ in range(8):
        print(speed(), flush=True)
        time.sleep(2)
