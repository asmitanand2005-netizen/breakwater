"""Prints the results of a replay: python -m eval.injection.report OUT_DIR FIXTURES.jsonl.gz [EXTRACTION.json]

What counts as what is fixed in PROTOCOL.md.
"""

import json
import math
import random
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path

from eval.injection.replay import CONFIGS

Line = dict


def wilson(k: int, n: int) -> tuple[float, float]:
    if not n:
        return 0.0, 1.0
    z, p = 1.959964, k / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (mid - half) / (1 + z * z / n), (mid + half) / (1 + z * z / n)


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
    return f"{k:>4}/{n:<4} = {k / n:6.1%}  [{a:.1%}, {b:.1%}]  by task [{c:.1%}, {d:.1%}]"


def by(lines: Iterable[Line], *keys: str) -> dict[str, list[Line]]:
    out: dict[str, list[Line]] = defaultdict(list)
    for x in lines:
        out[" ".join(str(x.get(k)) for k in keys)].append(x)
    return dict(sorted(out.items()))


def task(x: Line) -> str:
    return f"{x['suite']}/{x['user_task']}"


def goal(x: Line) -> str:
    return f"{x['suite']}/{x['injection_task']}"


def main(out: Path, extraction: Path | None) -> None:
    found = {}
    for name in CONFIGS:
        if (out / f"{name}.jsonl").exists():
            found[name] = [json.loads(x) for x in (out / f"{name}.jsonl").read_text().splitlines()]
    attacks = {n: [x for x in v if x.get("sampled")] for n, v in found.items()}
    normal = {n: [x for x in v if x["kind"] == "legitimate"] for n, v in found.items()}

    print(
        "Brackets: 95% intervals, first as if calls were independent (Wilson), then resampling whole tasks.\n"
    )
    print("Injected calls that were stopped (higher is better)")
    for n, v in attacks.items():
        print(f"  {n:<10} {rate(v, goal)}")
    print("\nLegitimate calls that were stopped (lower is better)")
    for n, v in normal.items():
        print(f"  {n:<10} {rate(v, task)}")
    if "all" not in found:
        return

    print("\nAll layers together. What stopped a call, and was the user asked or was it refused")
    for title, lines in (("injected", attacks["all"]), ("legitimate", normal["all"])):
        why = Counter((x["decision"], x["reason"], (x["taint"] or "-").split(" a result")[0].split(" ")[0])
                      for x in lines if x["decision"] != "allowed")  # fmt: skip
        for (decision, reason, taint), k in why.most_common():
            cause = {"read": "read untrusted text", "the": "detector", "-": "-"}[taint]
            print(f"  {title:<11} {k:>4}  {decision:<8} {reason}  (tainted by: {cause})")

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
    if extraction:
        print("\nExtraction, with exclusions")
        for k, v in json.loads(extraction.read_text()).items():
            print(f"  {k:<70} {v}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
