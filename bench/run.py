"""Benchmark runner: python -m bench.run --help

For each repeat and rate it runs the same load against every target, one target at a time with
only that target's containers up, alternating which goes first. Overhead is defined as
"p99 through the gateway minus p99 direct to the mock", inside one repeat at one offered rate.
"""

import argparse
import datetime
import json
import math
import os
import platform
import statistics
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bench import canary, targets

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench"
OUT = BENCH / "out"
COMPOSE = ["docker", "compose", "-f", str(BENCH / "compose.yaml"), "--profile", "*"]
GRID = [*range(1, 100), 99.5, 99.9, 99.95, 99.99]
STREAM_SHARE = 0.2
LABEL = "provisional, WSL2 laptop"
MAX_ERROR_RATE = 0.001
# Per CPU, not averaged: one busy sibling thread on the mock's core moves p99 by several ms.
MAX_BACKGROUND_CPU = {"cpu0": 0.15, "cpu1": 0.15}  # the OS core
MAX_BACKGROUND_CPU_ELSEWHERE = 0.06
GATEWAY_CPUS = ("cpu4", "cpu5", "cpu6", "cpu7", "cpu8", "cpu9")
# Both load generators share core 1. Short of CPU, they would send late and blame the gateway for it.
GENERATOR_CPUS = ("cpu2", "cpu3")
MAX_GENERATOR_CPU = 0.70  # of either thread, on average
MAX_GENERATOR_WAIT = 0.05  # share of the time in which a generator was ready to run but had no CPU
MAX_START_LAG_P99_MS = 5.0  # of the TTFT client; 1.0 to 2.4 in all saved runs, with a core to itself
MIN_SAMPLES_FOR_P99 = 10_000


def sh(cmd: list[str], timeout: float = 240, **kw: Any) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    if p.returncode:
        raise RuntimeError(f"{' '.join(cmd)}\n{p.stdout[-2000:]}\n{p.stderr[-2000:]}")
    return p.stdout.strip()


def log(msg: str) -> None:
    print(f"{datetime.datetime.now():%H:%M:%S} {msg}", flush=True)


def cpu_times() -> dict[str, tuple[int, int]]:
    """cpu name -> (busy, total) jiffies"""
    out = {}
    for line in Path("/proc/stat").read_text().splitlines():
        if line.startswith("cpu"):
            name, *rest = line.split()
            v = [int(x) for x in rest[:8]]
            out[name] = (sum(v) - v[3] - v[4], sum(v))
    return out


def utilisation(a: dict[str, tuple[int, int]], b: dict[str, tuple[int, int]]) -> dict[str, float]:
    return {k: round((b[k][0] - a[k][0]) / max(1, b[k][1] - a[k][1]), 3) for k in a}


def too_busy(cpu: dict[str, float]) -> dict[str, float]:
    return {
        k: v for k, v in cpu.items()
        if k != "cpu" and v > MAX_BACKGROUND_CPU.get(k, MAX_BACKGROUND_CPU_ELSEWHERE)
    }  # fmt: skip


def sample_cpu(seconds: float) -> dict[str, float]:
    a = cpu_times()
    time.sleep(seconds)
    return utilisation(a, cpu_times())


def wait_idle(tries: int = 20) -> dict[str, float]:
    """Refuse to measure while something else is using any CPU."""
    for _ in range(tries):
        cpu = sample_cpu(4)
        if not (busy := too_busy(cpu)):
            return cpu
        log(f"  waiting for idle CPUs, busy: {busy}")
    raise RuntimeError(f"CPUs still busy: {busy}; not measuring")


def quantiles(xs: list[float]) -> dict[str, float]:
    """Linear interpolation between order statistics, the same rule k6 uses."""
    s = sorted(xs)
    if not s:
        return {}

    def q(p: float) -> float:
        i = p / 100 * (len(s) - 1)
        lo = math.floor(i)
        return s[lo] + (s[min(lo + 1, len(s) - 1)] - s[lo]) * (i - lo)

    return {
        "count": len(s), "min": s[0], "max": s[-1], "avg": statistics.fmean(s),
        **{f"p({p})": q(p) for p in GRID},
    }  # fmt: skip


@dataclass
class Load:
    rate: int
    warmup: int
    duration: int


@dataclass
class Suite:
    args: argparse.Namespace
    meta: dict[str, Any]
    runs: list[dict[str, Any]] = field(default_factory=list)
    path: Path = Path()

    def save(self, complete: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        doc = {
            "label": LABEL,
            "complete": complete,
            **self.meta,
            "summary": summarise(self.runs, self.args.repeats),
        }
        self.path.write_text(json.dumps({**doc, "runs": self.runs}, indent=1) + "\n")


def k6_result(path: Path, load: Load) -> dict[str, Any]:
    m = json.loads(path.read_text())["metrics"]

    def count(name: str) -> int:
        return int(m.get(f"{name}{{scenario:measure}}", {}).get("values", {}).get("count", 0))

    offered = round(load.rate * (1 - STREAM_SHARE)) * load.duration
    return {
        "offered": offered, "ok": count("ok"), "failed": count("failed"), "timeouts": count("timeouts"),
        "dropped": count("dropped_iterations"),
        "latency_ms": m["latency{scenario:measure}"]["values"],
    }  # fmt: skip


def ttft_result(path: Path) -> dict[str, Any]:
    d = json.loads(path.read_text())
    good = [s for s in d["samples"] if s["ok"]]
    return {
        "offered": d["offered"], "ok": len(good), "failed": d["offered"] - len(good),
        "timeouts": sum(s.get("error") == "timeout" for s in d["samples"]),
        "client_start_lag_p99_ms": quantiles([s["start_lag"] * 1000 for s in d["samples"]])["p(99)"],
        "ttft_ms": quantiles([s["ttft"] * 1000 for s in good]),
        "total_ms": quantiles([s["total"] * 1000 for s in good]),
    }  # fmt: skip


def measure(target: targets.Target, load: Load, evidence: bool = True) -> dict[str, Any]:
    """Start only this target, load it, stop it."""
    sh([*COMPOSE, "down", "-v", "--remove-orphans"])
    background = wait_idle()
    machine = canary.wait_until_ready()
    sh(
        [*COMPOSE, "up", "-d", "--wait", "--wait-timeout", "180", "mock", *target.services],
        env={**os.environ, **target.env},
    )
    try:
        key = target.prepare(lambda service, cmd: sh([*COMPOSE, "exec", "-T", service, *cmd]))
        time.sleep(target.settle_s)
        OUT.mkdir(exist_ok=True)
        k6_out, ttft_out = OUT / "k6.json", OUT / "ttft.json"
        for f in (k6_out, ttft_out):
            f.unlink(missing_ok=True)
        regular = round(load.rate * (1 - STREAM_SHARE))
        times = ["-e", f"WARMUP_S={load.warmup}", "-e", f"DURATION_S={load.duration}"]
        k6 = [
            *COMPOSE, "run", "--rm", "-T", "--name", container("k6"),
            "-e", f"RATE={regular}", *times, "-e", f"BASE_URL={target.url}",
            "-e", f"API_KEY={key}", "-e", f"MODEL={target.model}", "-e", "OUT=/out/k6.json",
            "k6", "run", "--quiet", "/k6/chat.js",
        ]  # fmt: skip
        ttft = [
            *COMPOSE, "run", "--rm", "-T", "--name", container("ttft"),
            "ttft", "python", "-m", "bench.ttft_client",
            "--base-url", target.url, "--api-key", key, "--model", target.model,
            "--rate", str(load.rate - regular), "--warmup", str(load.warmup),
            "--duration", str(load.duration), "--out", "/out/ttft.json",
        ]  # fmt: skip
        procs = [subprocess.Popen(c, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) for c in (k6, ttft)]
        time.sleep(load.warmup + 2)
        began, first = time.monotonic(), {g: generator_time(g) for g in GENERATORS}
        used = container_cpu_s(target)
        seconds = max(1, load.duration - 4)
        cpu = sample_cpu(seconds)
        cpu_ms = (container_cpu_s(target) - used) * 1000 / (load.rate * seconds)
        elapsed, last = time.monotonic() - began, {g: generator_time(g) for g in GENERATORS}
        errs = [p.communicate()[1].decode()[-1500:] for p in procs]
        for p, e in zip(procs, errs, strict=True):
            if p.returncode:
                raise RuntimeError(f"load generator failed ({p.returncode}): {e}")
        execute = lambda service, cmd: sh([*COMPOSE, "exec", "-T", service, *cmd])  # noqa: E731
        extra = target.after(execute) if evidence else {}
        run: dict[str, Any] = {
            "regular": k6_result(k6_out, load),
            "stream": ttft_result(ttft_out),
            "extra": extra,
            "generators": {g: generator_use(first[g], last[g], elapsed) for g in GENERATORS},
        }
    finally:
        sh([*COMPOSE, "down", "-v", "--remove-orphans"])
    after = sample_cpu(4)
    machine |= {"after": canary.speed(), "on_mains_after": canary.on_mains()}
    run |= {"machine_speed": machine, "gateway_cpu_ms_per_request": round(cpu_ms, 2)}
    run |= {"cpu_during": cpu, "background_cpu_before": background, "background_cpu_after": after}
    return run | verdict(run, after, bool(target.services))


def verdict(run: dict[str, Any], after: dict[str, float], has_gateway: bool) -> dict[str, Any]:
    valid, why = validity(run)
    # Neither a pass nor a failure of the target: we cannot say what it would have done with proper load.
    if short := generators_short(run):
        valid = False
        why.append(f"inconclusive, load generators short of CPU: {short}")
    # Load that started mid-run shows up afterwards, or on cores this target should leave alone.
    noise = too_busy(after)
    if not has_gateway:
        noise |= too_busy({k: run["cpu_during"][k] for k in GATEWAY_CPUS})
    if noise:
        valid = False
        why.append(f"other work on the CPU: {noise}")
    return {"valid": valid, "why_invalid": why, "inconclusive": bool(short)}


def failed_run(error: Exception) -> dict[str, Any]:
    """A run that broke is a recorded invalid run, not a gap."""
    return {"valid": False, "why_invalid": [f"{type(error).__name__}: {error}"[:1500]]}


GENERATORS = ("k6", "ttft")


def container(generator: str) -> str:
    return f"breakwater-bench-{generator}-load"


def generator_time(generator: str) -> tuple[float, float]:
    """Seconds a load generator's container has used the CPU, and has waited for one, so far."""
    files = [f"/sys/fs/cgroup/cpu.{x}" for x in ("stat", "pressure")]
    return parse_cgroup(sh(["docker", "exec", container(generator), "cat", *files]))


def parse_cgroup(text: str) -> tuple[float, float]:
    """cpu.stat, then cpu.pressure. Its "some" line counts the time in which at least one task had to wait."""
    used = int(text.split("usage_usec ")[1].split()[0])
    some = next(x for x in text.splitlines() if x.startswith("some "))
    return used / 1e6, int(some.split("total=")[1]) / 1e6


def generator_use(a: tuple[float, float], b: tuple[float, float], seconds: float) -> dict[str, float]:
    return {"cpus_used": round((b[0] - a[0]) / seconds, 3), "waiting": round((b[1] - a[1]) / seconds, 4)}


def generators_short(run: dict[str, Any]) -> list[str]:
    """Reasons to think that k6 or the TTFT client did not get the CPU it needed."""
    why = [
        f"{c} {run['cpu_during'][c]:.0%} busy" for c in GENERATOR_CPUS
        if run["cpu_during"][c] > MAX_GENERATOR_CPU
    ]  # fmt: skip
    why += [
        f"{g} waited {u['waiting']:.1%} of the time" for g, u in run["generators"].items()
        if u["waiting"] > MAX_GENERATOR_WAIT
    ]  # fmt: skip
    if (lag := run["stream"]["client_start_lag_p99_ms"]) > MAX_START_LAG_P99_MS:
        why.append(f"ttft client started requests {lag:.1f} ms late at p99")
    return why


def container_cpu_s(target: targets.Target) -> float:
    """CPU seconds the gateway's container has used so far (all its processes)."""
    if not target.services:
        return 0.0
    stat = sh([*COMPOSE, "exec", "-T", target.services[0], "cat", "/sys/fs/cgroup/cpu.stat"])
    return int(stat.split("usage_usec ")[1].split()[0]) / 1e6


def validity(run: dict[str, Any]) -> tuple[bool, list[str]]:
    why = []
    if run["regular"]["dropped"]:
        why.append(f"{run['regular']['dropped']} dropped iterations")
    for kind in ("regular", "stream"):  # separately, or the larger class hides failures in the smaller
        offered = run[kind]["offered"]
        bad = offered - run[kind]["ok"]
        # constant-arrival-rate may place one arrival either side of the window edge
        if bad > 1 and bad / offered >= MAX_ERROR_RATE:
            why.append(f"{kind}: {bad}/{offered} not successful")
    return not why, why


METRICS: dict[str, Callable[[dict[str, Any], str], float]] = {
    "regular": lambda r, p: r["regular"]["latency_ms"][p],
    "stream_ttft": lambda r, p: r["stream"]["ttft_ms"][p],
    "stream_total": lambda r, p: r["stream"]["total_ms"][p],
}


def summarise(runs: list[dict[str, Any]], planned: int) -> list[dict[str, Any]]:
    """Median and spread over repeats of the paired differences."""
    rows = []
    for rate in sorted({r["rate"] for r in runs}):
        at = [r for r in runs if r["rate"] == rate]
        direct = {r["repeat"]: r for r in at if r["target"] == "direct"}
        for name in dict.fromkeys(r["target"] for r in at):
            mine = [r for r in at if r["target"] == name]
            row: dict[str, Any] = {
                "rate": rate, "target": name, "repeats": planned, "valid": sum(r["valid"] for r in mine),
                "sustained": sum(r["valid"] for r in mine) == planned,
                "inconclusive": sum(r.get("inconclusive", False) for r in mine),
            }  # fmt: skip
            pairs = [r for r in mine if r["valid"] and direct.get(r["repeat"], {}).get("valid")]
            for metric, get in METRICS.items():
                for p in ("p(50)", "p(95)", "p(99)"):
                    vals = [get(r, p) for r in mine if r["valid"]]
                    if vals:
                        row[f"{metric}_{p}_ms"] = spread(vals)
                    counts = [get(r, "count") for r in mine if r["valid"]]
                    if counts:
                        row[f"{metric}_samples_min"] = int(min(counts))
                    if name != "direct" and pairs:
                        added = [get(r, p) - get(direct[r["repeat"]], p) for r in pairs]
                        row[f"{metric}_added_{p}_ms"] = spread(added)
            rows.append(row)
    return rows


def spread(vals: list[float]) -> dict[str, Any]:
    med = statistics.median(vals)
    rel = (max(vals) - min(vals)) / abs(med) if med else math.inf
    return {
        "median": round(med, 2), "min": round(min(vals), 2), "max": round(max(vals), 2),
        "range_over_median": round(rel, 3), "unstable": rel > 0.10, "values": [round(v, 2) for v in vals],
    }  # fmt: skip


def label(row: dict[str, Any]) -> str:
    """NOT SUSTAINED only if a repeat failed for another reason than our own load generators."""
    if row["sustained"]:
        return ""
    unclear = row.get("inconclusive", 0)
    if row["valid"] + unclear == row["repeats"]:
        return f" INCONCLUSIVE ({unclear})"
    return " NOT SUSTAINED" + (f", {unclear} inconclusive" if unclear else "")


def table(rows: list[dict[str, Any]]) -> str:
    def cell(row: dict[str, Any], key: str) -> str:
        v = row.get(key)
        if not v:
            return "-"
        few = (
            "p(99)" in key
            and row[key.split("_added")[0].split("_p(")[0] + "_samples_min"] < MIN_SAMPLES_FOR_P99
        )
        marks = " *" * v["unstable"] + " †" * few
        return f"{v['median']:.1f} [{v['min']:.1f}, {v['max']:.1f}]{marks}"

    cols = {
        "regular p99": "regular_p(99)_ms", "added p99": "regular_added_p(99)_ms",
        "added p50": "regular_added_p(50)_ms",
        "TTFT p95": "stream_ttft_p(95)_ms", "added TTFT p95": "stream_ttft_added_p(95)_ms",
        "added TTFT p99": "stream_ttft_added_p(99)_ms",
    }  # fmt: skip
    head = ["rps", "target", "valid runs", *cols]
    lines = ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)]
    for r in rows:
        cells = [
            str(r["rate"]),
            r["target"],
            f"{r['valid']}/{r['repeats']}{label(r)}",
            *(cell(r, k) for k in cols.values()),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    note = (
        "ms, median [min, max] over valid repeats; * = range over 10% of the median (unstable); "
        f"† = under {MIN_SAMPLES_FOR_P99:,} samples per run, not a publishable p99. {LABEL}."
    )
    return "\n".join([*lines, "", note])


def metadata(a: argparse.Namespace) -> dict[str, Any]:
    dirty = bool(
        sh(
            [
                "git",
                "status",
                "--porcelain",
                "--",
                "src",
                "bench",
                "Dockerfile",
                "uv.lock",
                ":!bench/results",
            ],
            cwd=ROOT,
        )
    )
    cpu = next(x for x in Path("/proc/cpuinfo").read_text().splitlines() if x.startswith("model name"))
    config = json.loads(sh([*COMPOSE, "config", "--format", "json"]))["services"]
    for service in config.values():  # keep pinning and images, not local paths
        for k in ("volumes", "build"):
            service.pop(k, None)
    return {
        "started": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "git_sha": sh(["git", "rev-parse", "HEAD"], cwd=ROOT), "git_dirty": dirty,
        "args": {k: v for k, v in vars(a).items()},
        "hardware": {
            "cpu": cpu.split(":")[1].strip(), "logical_cpus": os.cpu_count(), "kernel": platform.release(),
            "mem_total": Path("/proc/meminfo").read_text().splitlines()[0].split()[1] + " kB",
            "docker": sh(["docker", "version", "--format", "{{.Server.Version}}"]),
        },
        "definition": "added p99 = p99 via the gateway minus p99 direct to the mock, same repeat and rate",
        "pinning": {k: v.get("cpuset") for k, v in config.items()},
        "bench_image": sh(["docker", "image", "inspect", "breakwater:bench", "--format", "{{.Id}}"]),
        "services": config,
    }  # fmt: skip


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--targets", default="direct", help=f"comma list of {', '.join(targets.ALL)}")
    ap.add_argument("--rates", default="200")
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--warmup", type=int, default=60)
    ap.add_argument("--duration", type=int, default=300)
    ap.add_argument("--no-evidence", action="store_true", help="skip counting usage rows and traces")
    ap.add_argument("--name", default="run", help="suffix for the result file")
    a = ap.parse_args()
    names = a.targets.split(",")
    sh([*COMPOSE, "build", "mock"], timeout=900)
    suite = Suite(a, metadata(a))
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    # Anything shorter than the full protocol is kept apart so it cannot be mistaken for a result.
    full = not a.no_evidence and a.warmup >= 60 and a.duration >= 300 and a.repeats >= 5
    folder = BENCH / "results" if full else BENCH / "results" / "exploratory"
    suite.meta["full_protocol"] = full
    if full and suite.meta["git_dirty"]:
        raise SystemExit("commit first: a full run must be traceable to a commit")
    suite.path = folder / f"{stamp}-{suite.meta['git_sha'][:8]}-{a.name}.json"
    for repeat in range(a.repeats):
        for rate in (int(r) for r in a.rates.split(",")):
            order = names[repeat % len(names) :] + names[: repeat % len(names)]
            for pos, name in enumerate(order):
                log(f"repeat {repeat + 1}/{a.repeats} rate {rate} target {name}")
                try:
                    run = measure(targets.ALL[name], Load(rate, a.warmup, a.duration), not a.no_evidence)
                except Exception as e:
                    run = failed_run(e)
                run = {"target": name, "rate": rate, "repeat": repeat, "position": pos} | run
                suite.runs.append(run)
                suite.save(complete=False)
                p99 = run.get("regular", {}).get("latency_ms", {}).get("p(99)", math.nan)
                ttft = run.get("stream", {}).get("ttft_ms", {}).get("p(99)", math.nan)
                verdict = "valid" if run["valid"] else f"INVALID {run['why_invalid']}"
                m = run.get("machine_speed", {})
                log(
                    f"  p99 {p99:.1f} ms, ttft p99 {ttft:.1f} ms, {verdict}, machine {m.get('before')}"
                    f" -> {m.get('after')}, {run.get('gateway_cpu_ms_per_request')} CPU ms per request"
                )
    suite.save(complete=True)
    print(table(summarise(suite.runs, a.repeats)))
    print(f"\nsaved {suite.path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
