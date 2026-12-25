import random

import numpy as np

from bench.run import quantiles, spread, summarise, validity


def run(target="direct", repeat=0, p99=200.0, dropped=0, failed=0, valid=True):
    q = {"p(50)": p99 - 1, "p(99)": p99}
    return {
        "target": target,
        "rate": 200,
        "repeat": repeat,
        "valid": valid,
        "regular": {"offered": 48000, "ok": 48000 - failed, "dropped": dropped, "latency_ms": q},
        "stream": {"offered": 12000, "ok": 12000, "ttft_ms": q, "total_ms": q},
    }


def test_quantiles_match_numpy():
    xs = [random.lognormvariate(5, 1) for _ in range(5000)]
    q = quantiles(xs)
    for p in (1, 50, 99, 99.9):
        assert np.isclose(q[f"p({p})"], np.percentile(xs, p))
    assert q["count"] == 5000


def test_validity_limits():
    assert validity(run())[0]
    assert validity(run(failed=59))[0]
    assert not validity(run(failed=60))[0]  # exactly 0.1% is not "under 0.1%"
    assert not validity(run(dropped=1))[0]


def test_overhead_is_paired_within_a_repeat():
    # Unpaired medians would give 300-210=90; pairing gives the median of 100, 90, 80.
    direct = [run(repeat=i, p99=v) for i, v in enumerate((200, 210, 220))]
    gw = [run("gw", i, 300) for i in range(3)]
    row = next(r for r in summarise(direct + gw) if r["target"] == "gw")
    assert row["regular_added_p(99)_ms"]["values"] == [100, 90, 80]


def test_invalid_repeats_are_excluded_but_counted():
    rows = summarise([run(), run(repeat=1), run("gw", 0, 250), run("gw", 1, 999, valid=False)])
    gw = next(r for r in rows if r["target"] == "gw")
    assert (gw["repeats"], gw["valid"]) == (2, 1)
    assert gw["regular_added_p(99)_ms"]["values"] == [50]


def test_unstable_flag():
    assert not spread([100, 105, 110])["unstable"]
    assert spread([100, 105, 111])["unstable"]
