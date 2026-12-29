import json
import random

import numpy as np

from bench.run import (
    Load,
    failed_run,
    generator_use,
    generators_short,
    k6_result,
    parse_cgroup,
    quantiles,
    spread,
    summarise,
    table,
    too_busy,
    ttft_result,
    validity,
    verdict,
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


CGROUP = """usage_usec {used}
user_usec 1
some avg10=0.00 avg60=0.00 avg300=0.00 total={waited}
full avg10=0.00 avg60=0.00 avg300=0.00 total=999999999"""


def test_generator_use_counts_any_waiting_task():
    a = parse_cgroup(CGROUP.format(used=1_000_000, waited=500_000))
    b = parse_cgroup(CGROUP.format(used=6_000_000, waited=1_500_000))
    assert generator_use(a, b, 10) == {"cpus_used": 0.5, "waiting": 0.1}


def generators(cpu3=0.3, k6=0.0, ttft=0.0, lag=1.3):
    return {
        "cpu_during": {"cpu2": 0.3, "cpu3": cpu3, "cpu4": 0.99},
        "generators": {"k6": {"waiting": k6}, "ttft": {"waiting": ttft}},
        "stream": {"client_start_lag_p99_ms": lag},
    }


def test_a_load_generator_short_of_cpu_is_noticed():
    assert generators_short(generators()) == []  # a busy gateway core is not their problem
    for short in ({"cpu3": 0.71}, {"k6": 0.06}, {"ttft": 0.06}, {"lag": 5.1}):
        assert len(generators_short(generators(**short))) == 1, short


def test_the_verdict_asks_about_the_generators():
    quiet, load = {"cpu2": 0.0}, run() | {"cpu_during": {f"cpu{i}": 0.03 for i in range(12)}}
    load["generators"] = {"k6": {"waiting": 0.05}, "ttft": {"waiting": 0.05}}
    load["stream"]["client_start_lag_p99_ms"] = 5.0
    assert verdict(load, quiet, True) == {"valid": True, "why_invalid": [], "inconclusive": False}
    load["generators"]["k6"]["waiting"] = 0.051
    v = verdict(load, quiet, True)
    assert (v["valid"], v["inconclusive"], len(v["why_invalid"])) == (False, True, 1)
    load["generators"]["k6"]["waiting"] = 0.0
    load["cpu_during"]["cpu8"] = 0.5  # the gateway's own core: only noise if there is no gateway
    assert verdict(load, quiet, True)["valid"]
    v = verdict(load, quiet, False)
    assert (v["valid"], v["inconclusive"]) == (False, False)


def measured(waiting=0.0, **kw):
    r = run(**kw) | {"cpu_during": {f"cpu{i}": 0.03 for i in range(12)}}
    r["generators"] = {"k6": {"waiting": waiting}, "ttft": {"waiting": 0.0}}
    r["stream"]["client_start_lag_p99_ms"] = 1.3
    return r


def test_the_targets_own_failures_still_count():
    quiet = {"cpu2": 0.0}
    v = verdict(measured(dropped=1), quiet, True)
    assert (v["valid"], v["inconclusive"]) == (False, False)
    v = verdict(measured(dropped=1, waiting=0.06), quiet, True)  # both: every reason is kept
    assert (v["valid"], v["inconclusive"], len(v["why_invalid"])) == (False, True, 2)
    v = verdict(measured(), {"cpu8": 0.5}, True)  # something else was running afterwards
    assert (v["valid"], v["inconclusive"]) == (False, False)
    crashed = {"target": "direct", "rate": 200, "repeat": 4} | failed_run(RuntimeError("k6 died"))
    shown = table(summarise([*(run(repeat=i) for i in range(4)), crashed], 5))
    assert "4/5 NOT SUSTAINED |" in shown and "inconclusive" not in shown.lower()


def test_a_shortage_of_our_own_is_not_the_targets_failure():
    unclear = run(repeat=4, valid=False) | {"inconclusive": True}
    rows = summarise([*(run(repeat=i) for i in range(4)), unclear], 5)
    assert not rows[0]["sustained"]  # and not a pass either
    assert "4/5 INCONCLUSIVE (1)" in table(rows) and "NOT SUSTAINED" not in table(rows)
    rows = summarise([*(run(repeat=i) for i in range(3)), run(repeat=3, valid=False), unclear], 5)
    assert "3/5 NOT SUSTAINED, 1 inconclusive" in table(rows)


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
