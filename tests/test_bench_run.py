import json
import random

import numpy as np

from bench.run import (
    Load,
    failed_run,
    k6_result,
    quantiles,
    spread,
    summarise,
    table,
    too_busy,
    ttft_result,
    validity,
)


def run(target="direct", repeat=0, p99=200.0, dropped=0, failed=0, stream_failed=0, valid=True):
    q = {"count": 12000, "p(50)": p99 - 1, "p(95)": p99 - 0.5, "p(99)": p99}
    return {
        "target": target,
        "rate": 200,
        "repeat": repeat,
        "valid": valid,
        "regular": {"offered": 48000, "ok": 48000 - failed, "dropped": dropped, "latency_ms": q},
        "stream": {"offered": 12000, "ok": 12000 - stream_failed, "ttft_ms": q, "total_ms": q},
    }


def test_quantiles_match_numpy():
    xs = [random.lognormvariate(5, 1) for _ in range(5000)]
    q = quantiles(xs)
    for p in (1, 50, 99, 99.9):
        assert np.isclose(q[f"p({p})"], np.percentile(xs, p))
    assert q["count"] == 5000


def test_validity_limits():
    assert validity(run())[0]
    assert validity(run(failed=47))[0]
    assert not validity(run(failed=48))[0]  # exactly 0.1% is not "under 0.1%"
    assert not validity(run(dropped=1))[0]
    assert not validity(run(stream_failed=12))[0]  # not diluted by 48,000 good regular requests


def test_overhead_is_paired_within_a_repeat():
    # Unpaired medians would give 300-210=90; pairing gives the median of 100, 90, 80.
    direct = [run(repeat=i, p99=v) for i, v in enumerate((200, 210, 220))]
    gw = [run("gw", i, 300) for i in range(3)]
    row = next(r for r in summarise(direct + gw, 3) if r["target"] == "gw")
    assert row["regular_added_p(99)_ms"]["values"] == [100, 90, 80]


def test_invalid_repeats_are_excluded_but_counted():
    rows = summarise([run(), run(repeat=1), run("gw", 0, 250), run("gw", 1, 999, valid=False)], 2)
    gw = next(r for r in rows if r["target"] == "gw")
    assert (gw["repeats"], gw["valid"], gw["sustained"]) == (2, 1, False)
    assert "NOT SUSTAINED" in table(rows)
    assert gw["regular_added_p(99)_ms"]["values"] == [50]


def test_unstable_flag():
    assert not spread([100, 105, 110])["unstable"]
    assert spread([100, 105, 111])["unstable"]


def test_missing_and_crashed_repeats_count_against_the_target():
    crashed = {"target": "direct", "rate": 200, "repeat": 1} | failed_run(RuntimeError("k6 died"))
    rows = summarise([run(), crashed], 5)
    assert (rows[0]["valid"], rows[0]["repeats"], rows[0]["sustained"]) == (1, 5, False)


def test_one_busy_core_is_noticed():
    cpu = {"cpu": 0.02, "cpu0": 0.1, "cpu8": 0.01, "cpu9": 0.55}
    assert too_busy(cpu) == {"cpu9": 0.55}


def test_too_few_samples_are_marked():
    few = run()
    few["stream"]["ttft_ms"] = {"count": 3000, "p(50)": 1, "p(95)": 1.5, "p(99)": 2}
    line = table(summarise([few], 1)).splitlines()[2]
    assert line.count("†") == 0  # p95 needs fewer samples
    gw = json.loads(json.dumps(few)) | {"target": "gw"}
    line = table(summarise([few, gw], 1)).splitlines()[3]
    assert line.count("†") == 1


def test_k6_result_reads_only_the_measured_scenario(tmp_path):
    f = tmp_path / "k6.json"
    values = {"latency{scenario:measure}": {"p(99)": 7}, "latency": {"p(99)": 999}}
    values |= {"ok{scenario:measure}": {"count": 1599}, "ok": {"count": 5000}}
    values |= {"dropped_iterations{scenario:measure}": {"count": 1}}
    f.write_text(json.dumps({"metrics": {k: {"values": v} for k, v in values.items()}}))
    r = k6_result(f, Load(200, 60, 10))
    assert (r["offered"], r["ok"], r["dropped"], r["failed"]) == (1600, 1599, 1, 0)
    assert r["latency_ms"]["p(99)"] == 7


def test_ttft_result_drops_failures_from_latency_but_counts_them(tmp_path):
    f = tmp_path / "t.json"
    good = {"ok": True, "start_lag": 0, "ttft": 0.2, "total": 0.7}
    bad = {"ok": False, "start_lag": 0, "ttft": 9, "error": "timeout"}
    f.write_text(json.dumps({"offered": 3, "samples": [good, good, bad]}))
    r = ttft_result(f)
    assert (r["offered"], r["ok"], r["failed"], r["timeouts"], r["ttft_ms"]["max"]) == (3, 2, 1, 1, 200)
