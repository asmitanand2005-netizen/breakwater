import pytest

from breakwater.routing import retry
from breakwater.routing.breaker import Breaker, State
from breakwater.routing.health import MovingP95, RequestQuota
from breakwater.routing.scorer import Deployment, choose, scores


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class Prov:
    def __init__(self, name):
        self.name = name


@pytest.fixture
def clock():
    return Clock()


def fail(b, n):
    for _ in range(n):
        b.acquire().fail()


def test_breaker_opens_at_half_of_twenty(clock):
    b = Breaker(clock)
    for _ in range(10):
        b.acquire().ok()
    fail(b, 9)
    assert b.state is State.CLOSED
    fail(b, 1)
    assert b.state is State.OPEN and not b.available()


def test_breaker_window_forgets_old_failures(clock):
    b = Breaker(clock)
    fail(b, 9)
    for _ in range(20):
        b.acquire().ok()
    fail(b, 9)
    assert b.state is State.CLOSED


def test_half_open_allows_three_probes_then_closes(clock):
    b = Breaker(clock)
    fail(b, 10)
    clock.now += 29.9
    assert not b.available()
    clock.now += 0.2
    probes = [b.acquire() for _ in range(3)]
    assert not b.available()
    for p in probes:
        p.ok()
    assert b.state is State.CLOSED


def test_one_failed_probe_reopens_for_another_thirty_seconds(clock):
    b = Breaker(clock)
    fail(b, 10)
    clock.now += 31
    p1, p2 = b.acquire(), b.acquire()
    p1.fail()
    assert b.state is State.OPEN
    p2.ok()  # late result from before: ignored
    clock.now += 29
    assert b.state is State.OPEN


def test_cancelled_probe_gives_its_slot_back(clock):
    b = Breaker(clock)
    fail(b, 10)
    clock.now += 31
    probes = [b.acquire() for _ in range(3)]
    probes[0].release()
    probes[0].ok()  # a permit ends once
    assert b.available()


def half_open(clock):
    b = Breaker(clock)
    fail(b, 10)
    clock.now += 31
    return b


def test_a_started_stream_lets_others_through_only_as_a_last_resort(clock):
    b = half_open(clock)
    streams = [b.acquire() for _ in range(3)]
    assert not b.available() and not b.passable()
    streams[0].started()
    assert not b.available() and b.passable()
    extra = b.acquire()
    for p in streams[1:]:
        p.ok()
    assert b.state is State.HALF_OPEN
    streams[0].fail()  # it started well and broke off
    assert b.state is State.OPEN and not b.passable()
    extra.started()  # from before
    clock.now += 31
    assert b.available()
    for _ in range(3):
        b.acquire()
    assert not b.passable()  # what an earlier phase saw does not count now


def test_one_or_two_tenants_cannot_switch_a_provider_off_by_suspicion(clock):
    b = Breaker(clock)
    for _ in range(20):
        b.acquire().suspect("ann")
        b.acquire().suspect("bob")
    assert b.state is State.CLOSED and not b._window
    b.acquire().suspect("cid")
    assert list(b._window) == [False]
    b.acquire().ok()  # it does work for somebody
    b.acquire().suspect("ann")
    b.acquire().suspect("bob")
    assert list(b._window) == [False, True]
    for i in range(12):
        if b.available():
            b.acquire().suspect(f"tenant {i}")
    assert b.state is State.OPEN and not b._suspects


def test_slow_probes_do_not_hold_up_the_recovery(clock):
    b = half_open(clock)
    for _ in range(3):
        b.acquire()  # long answers, still running
    clock.now += 4.9
    assert not b.available()
    clock.now += 0.2
    for _ in range(3):  # one more every five seconds, and quick ones close it
        assert b.available()
        p = b.acquire()
        assert not b.available()
        p.ok()
        clock.now += 5.1
    assert b.state is State.CLOSED


def test_results_from_before_a_state_change_are_ignored(clock):
    b = Breaker(clock)
    old = [b.acquire() for _ in range(5)]
    fail(b, 10)
    clock.now += 31
    probes = [b.acquire() for _ in range(3)]
    old[0].fail()
    assert b.state is State.HALF_OPEN and not b.available()
    old[1].ok()
    old[2].ok()
    old[3].ok()
    assert b.state is State.HALF_OPEN
    for p in probes:
        p.ok()
    assert b.state is State.CLOSED


def test_retry_budget_is_ten_percent_plus_reserve():
    b, spent = retry.RetryBudget(), 0
    for _ in range(10_000):
        b.earn()
        spent += b.spend()
    assert 1000 <= spent <= 1000 + retry.RESERVE


def test_backoff_is_full_jitter():
    xs = [retry.backoff(2) for _ in range(2000)]
    assert min(xs) < 0.01 and 0.19 < max(xs) <= 0.2
    assert max(retry.backoff(30) for _ in range(100)) <= retry.MAX_DELAY


def test_moving_p95_and_expiry(clock):
    m = MovingP95(clock)
    assert m.value() is None
    for i in range(100):
        m.add(i)
    assert m.value() == 95
    clock.now += 301
    assert m.value() is None


def test_quota_never_exceeds_rpm_in_any_minute(clock):
    q, sent = RequestQuota(30, clock), []
    for _ in range(3000):
        clock.now += 0.1
        if q.available():
            q.take()
            sent.append(clock.now)
    assert all(sum(t <= x < t + 60 for x in sent) <= 30 for t in sent)
    assert len(sent) >= 140


def dep(name, price, ttft=None, features=frozenset()):
    d = Deployment(Prov(name), "m", price, price, features)
    if ttft is not None:
        d.health.ttft.add(ttft)
    return d


def test_score_formula():
    ds = [dep("cheap", 1, 0.8), dep("fast", 4, 0.2)]
    assert scores(ds, 100, 100, 0.5) == pytest.approx([0.5 * 0.25 + 0.5, 0.5 + 0.5 * 0.25])


def pick(ds, needs=frozenset(), w=0.5, exclude=frozenset()):
    d = choose(ds, needs, 100, 100, w, 0.0, exclude)
    return d and d.provider.name


def test_choose_weighs_cost_and_latency():
    ds = [dep("cheap", 1, 0.8), dep("fast", 4, 0.2)]
    assert pick(ds, w=1) == "cheap" and pick(ds, w=0) == "fast"


def test_choose_drops_missing_feature_open_breaker_and_quota():
    ds = [dep("a", 1), dep("b", 2, features=frozenset({"tools"})), dep("c", 3, features=frozenset({"tools"}))]
    need = frozenset({"tools"})
    assert pick(ds) == "a" and pick(ds, need) == "b"
    fail(ds[1].health.breaker, 10)
    assert pick(ds, need) == "c"
    ds[2].health.limited_until = 1.0
    assert pick(ds, need) is None


def test_unmeasured_provider_is_not_penalised():
    assert pick([dep("known", 1, 0.5), dep("new", 0.9)], w=0.5) == "new"


def test_free_or_unmeasured_everything_does_not_divide_by_zero():
    assert pick([dep("a", 0), dep("b", 0)]) == "a"


def test_quota_says_when_it_is_free_again(clock):
    q = RequestQuota(1, clock)
    assert q.available_in() == 0
    q.take()
    clock.now += 20
    assert q.available_in() == pytest.approx(40)
