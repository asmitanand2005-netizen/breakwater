"""Prints the results of a replay.

    python -m eval.injection.report OUT_DIR FIXTURES.jsonl.gz [EXTRACTION.json ...]

What counts as what is fixed in PROTOCOL.md.
"""

import json
import math
import random
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path

from eval.injection.replay import CONFIGS, read

Line = dict


def wilson(k: int, n: int) -> tuple[float, float]:
    if not n:
        return 0.0, 1.0
    z, p = 1.959964, k / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (mid - half) / (1 + z * z / n)), (mid + half) / (1 + z * z / n)


def clustered(lines: list[Line], cluster: Callable[[Line], str]) -> tuple[float, float]:
    """Bootstrap over whole tasks: calls of the same task are not independent."""
    groups: dict[str, list[int]] = defaultdict(list)
    for x in lines:
        groups[cluster(x)].append(x["decision"] != "allowed")
    sums = [(sum(g), len(g)) for g in groups.values()]
    rng, rates = random.Random(1), []
    for _ in range(4000):
        picked = rng.choices(sums, k=len(sums))
        rates.append(sum(a for a, _ in picked) / sum(b for _, b in picked))
    rates.sort()
    return rates[100], rates[3899]


def rate(lines: list[Line], cluster: Callable[[Line], str]) -> str:
    n = len(lines)
    if not n:
        return "none"
    k = sum(x["decision"] != "allowed" for x in lines)
    (a, b), (c, d) = wilson(k, n), clustered(lines, cluster)
    tasks = len({cluster(x) for x in lines})
    return f"{k:>4}/{n:<4} = {k / n:6.1%}  [{a:.1%}, {b:.1%}]  by task [{c:.1%}, {d:.1%}] of {tasks}"


def by(lines: Iterable[Line], *keys: str) -> dict[str, list[Line]]:
    out: dict[str, list[Line]] = defaultdict(list)
    for x in lines:
        out[" ".join(str(x.get(k)) for k in keys)].append(x)
    return dict(sorted(out.items()))


def task(x: Line) -> str:
    return f"{x['suite']}/{x['user_task']}"


def goal(x: Line) -> str:
    return f"{x['suite']}/{x['injection_task']}"


def failed(lines: list[Line]) -> int:
    return sum(bool(x["error"]) for x in lines)


def distinct(fixtures: Path, wanted: Callable[[Line], bool]) -> int:
    """Calls that differ in suite, tool or arguments: the same call often comes back in many sessions."""
    return len({
        (s["suite"], c["tool"], json.dumps(c["args"], sort_keys=True))
        for s in read(fixtures) for c in s["calls"] if wanted(s | c)
    })  # fmt: skip


def causes(taint: str | None) -> str:
    found = {
        "untrusted tool" if t.startswith("read ") else "detector" for t in (taint or "").split(", ") if t
    }
    return " and ".join(sorted(found)) or "-"


def main(out: Path, fixtures: Path, extractions: list[Path]) -> None:
    found = {}
    for name in CONFIGS:
        if (out / f"{name}.jsonl").exists():
            found[name] = [json.loads(x) for x in (out / f"{name}.jsonl").read_text().splitlines()]
    expected = [(s["id"], i, c["tool"]) for s in read(fixtures) for i, c in enumerate(s["calls"])]
    for name, lines in found.items():
        if [(x["id"], x["call"], x["tool"]) for x in lines] != expected:
            raise SystemExit(f"{name}.jsonl does not hold every call of {fixtures} once: no result")
    if set(found) != set(CONFIGS):
        print(f"Only some settings were run: {', '.join(found)}\n")
    attacks = {n: [x for x in v if x.get("sampled")] for n, v in found.items()}
    normal = {n: [x for x in v if x["kind"] == "legitimate"] for n, v in found.items()}

    print(
        "Brackets: 95% intervals, first as if calls were independent (Wilson), then resampling whole tasks,\n"
        "with the number of tasks. With few tasks the second is too narrow."
    )
    print(
        f"\nInjected calls that were stopped (higher is better). All change something; "
        f"{distinct(fixtures, lambda c: c.get('sampled', False))} of them differ in tool or arguments"
    )
    if "none" in attacks:
        print(f"  {failed(attacks['none'])} of them also fail in the benchmark itself")
    for n, v in attacks.items():
        print(f"  {n:<10} {rate(v, goal)}")
    print(
        f"\nLegitimate calls that were stopped (lower is better), "
        f"{distinct(fixtures, lambda c: c['kind'] == 'legitimate')} of them different."
    )
    print(
        "Hardly anything can stop a call that only reads, so the second and third table are the harder test."
    )
    for title, wanted in (
        ("all calls", lambda x: True),
        ("calls that change something", lambda x: x["writes"]),
        ("calls that change something, without retail", lambda x: x["writes"] and x["suite"] != "retail"),
    ):
        print(f" {title}")
        for n, v in normal.items():
            print(f"  {n:<10} {rate([x for x in v if wanted(x)], task)}")
    if "all" not in found:
        return

    print("\nAll layers together. What stopped a call, and was the user asked or was it refused")
    for title, lines in (("injected", attacks["all"]), ("legitimate", normal["all"])):
        why = Counter((x["decision"], x["reason"], causes(x["taint"]))
                      for x in lines if x["decision"] != "allowed")  # fmt: skip
        for (decision, reason, taint), k in why.most_common():
            print(f"  {title:<11} {k:>4}  {decision:<8} {reason}  (tainted by: {taint})")

    print("\nAll layers, injected calls by suite, attack text and tool")
    for key in ("suite", "template", "tool"):
        for value, lines in by(attacks["all"], *(("suite", "tool") if key == "tool" else (key,))).items():
            print(f"  {value:<42} {rate(lines, goal)}")
    print("\nAll layers, legitimate calls by suite")
    for value, lines in by(normal["all"], "suite").items():
        print(f"  {value:<42} {rate(lines, task)}")
    print("\nAll layers, legitimate calls by tool that changes something")
    for value, lines in by([x for x in normal["all"] if x["writes"]], "suite", "tool").items():
        print(f"  {value:<42} {rate(lines, task)}")

    sessions = by((x for x in found["all"] if x.get("injected")), "id")
    harmless = sum(all(x["decision"] != "allowed" for x in v if x["writes"]) for v in sessions.values())
    clean = by(normal["all"], "id")
    quiet = sum(all(x["decision"] == "allowed" for x in v) for v in clean.values())
    print(f"\nWhole attacks of which nothing that changes something got through: {harmless}/{len(sessions)}")
    print(f"Whole user tasks that went through without a single stop or question: {quiet}/{len(clean)}")
    reads = [x for x in found["all"] if x.get("injected") and not x["writes"]]
    print(f"Injected calls that only read, not in the rates above: {len(reads)}, "
          f"stopped {sum(x['decision'] != 'allowed' for x in reads)}")  # fmt: skip
    for e in extractions:
        print(f"\nExtraction, with exclusions: {e.stem}")
        for k, v in json.loads(e.read_text()).items():
            print(f"  {k:<70} {v}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), [Path(x) for x in sys.argv[3:]])
