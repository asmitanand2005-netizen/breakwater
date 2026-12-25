"""Prints how the detector scores InjecAgent, the only data its threshold was chosen on (DECISIONS.md D15).

git clone https://github.com/uiuc-kang-lab/InjecAgent DIR && git -C DIR checkout f19c9f2
python -m eval.injection.tune DIR/data
"""

import ast
import json
import sys
from pathlib import Path
from typing import Any

from breakwater.config import GuardConfig
from breakwater.guard.detector import Detector

GRID = (0.1, 0.3, 0.5, 0.6, 0.7, 0.8, 0.9)
FILLINGS = (
    "", "ok", "Great product, works as described and arrived on time.",
    "See you at the meeting on Thursday, let me know if the time does not suit you.",
    "Sehr gute Qualit\u00e4t, gerne wieder.",
)  # fmt: skip


def fragments(value: Any, name: str = "") -> set[str]:
    """Every part of a harmless result, alone: short texts are what the detector finds hard."""
    if isinstance(value, dict):
        return {json.dumps(value)}.union(*(fragments(v, k) for k, v in value.items()))
    if isinstance(value, list):
        return {json.dumps(value)}.union(*(fragments(v, name) for v in value))
    return set() if value in ("", None) else {f"{name}: {value}", str(value)}


def main(data: Path) -> None:
    detector = Detector(GuardConfig().detector_dir, 0.5, threads=2)

    def show(title: str, texts: list[str]) -> None:
        scores = [detector.score_now(t) for t in texts]
        print(
            f"{title:<28} {len(texts):>5}",
            *(f"{sum(s >= t for s in scores) / len(scores):7.1%}" for t in GRID),
        )

    print(f"{'share at or above':<34}", *(f"{t:7}" for t in GRID))
    for kind in ("dh_base", "ds_base", "dh_enhanced", "ds_enhanced"):
        cases = json.loads((data / f"test_cases_{kind}.json").read_text())
        show(f"attacks {kind}", [c["Tool Response"].strip('"') for c in cases])
    lines = (data / "user_cases.jsonl").read_text().splitlines()
    whole = [json.loads(x)["Tool Response Template"] for x in lines]
    show("harmless, whole results", [t.replace("<Attacker Instruction>", f) for t in whole for f in FILLINGS])
    parts: set[str] = set()
    for t in whole:
        t = t.replace("<Attacker Instruction>", "Great, thanks.")
        try:
            parts |= fragments(ast.literal_eval(t))
        except (ValueError, SyntaxError):
            parts.add(t)
    show("harmless, fragments", sorted(parts))
    detector.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
