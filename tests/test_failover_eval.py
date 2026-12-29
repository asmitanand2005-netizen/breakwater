import json

import pytest

from eval.failover.run import EXPECTED, SCENARIOS, judge, percent, summarise, table

CONTROL, STEADY = SCENARIOS[0], SCENARIOS[1]


def runs(sc, *rates, valid=True):
    return [
        {
            "scenario": sc.name, "valid": valid, "planned": 1000, "ok": round(1000 * r), "rate": r,
            "planned_by_second": [100] * 10, "ok_by_second": [round(100 * r)] * 10,
        }
        for r in rates
    ]  # fmt: skip


def test_every_repeat_must_reach_the_threshold():
    assert summarise(runs(STEADY, *[0.99] * 5), [STEADY], 5)[0]["passed"]
    assert not summarise(runs(STEADY, 1, 1, 1, 1, 0.989), [STEADY], 5)[0]["passed"]  # the mean would pass
    assert not summarise(runs(CONTROL, 1, 1, 1, 1, 0.998), [CONTROL], 5)[0]["passed"]


def test_missing_broken_and_invalid_repeats_do_not_pass():
    good = runs(STEADY, 1, 1, 1, 1)
    assert not summarise(good, [STEADY], 5)[0]["passed"]
    broken = {"scenario": STEADY.name, "valid": False, "why_invalid": ["boom"]}
    assert not summarise([*good, broken], [STEADY], 5)[0]["passed"]
    assert not summarise(good + runs(STEADY, 1, valid=False), [STEADY], 5)[0]["passed"]


def test_nothing_may_be_quoted_without_the_control():
    rows = summarise(runs(CONTROL, *[0.998] * 5) + runs(STEADY, *[1] * 5), [CONTROL, STEADY], 5)
    assert "nothing here may be quoted" in table(rows)


def test_rates_are_never_rounded_up():
    assert percent(0.98999) == "98.99%"
    assert percent(0.99) == "99.00%"


def stream(*texts, done=True, error=False):
    events = [{"choices": [{"delta": {"content": t}}]} for t in texts]
    if error:
        events.append({"error": {"code": "upstream_error"}})
    lines = [json.dumps(e) for e in events] + (["[DONE]"] if done else [])
    return "".join(f"data: {x}\n\n" for x in lines).encode()


@pytest.mark.parametrize(
    "raw,ok",
    [
        (stream(EXPECTED), True),
        (stream(EXPECTED[:50], EXPECTED[50:]), True),
        (stream(EXPECTED[:50]), False),
        (stream(EXPECTED, done=False), False),
        (stream(EXPECTED, error=True, done=False), False),
    ],
)
def test_only_a_complete_stream_is_a_success(raw, ok):
    assert (judge(raw, True) == "ok") is ok


def test_an_empty_200_is_a_failure():
    assert judge(json.dumps({"choices": [{"message": {"content": ""}}]}).encode(), False) != "ok"
