"""Circuit breaker, one per provider and model, per worker process."""

import enum
import time
from collections import deque
from collections.abc import Callable

WINDOW = 20
OPEN_AT_FAILURES = 10  # 50% of the window
OPEN_SECONDS = 30.0
PROBES = 3
SUSPECT_TENANTS = 3
PROBE_WAIT = 5.0  # a probe that takes longer no longer holds up the next one


class State(enum.Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class Permit:
    """Permission for one call. Exactly one of ok, fail or release ends it; later calls do nothing."""

    __slots__ = ("_breaker", "_epoch", "_done")

    def __init__(self, breaker: "Breaker", epoch: int) -> None:
        self._breaker, self._epoch, self._done = breaker, epoch, False

    def _end(self, outcome: bool | None) -> None:
        if not self._done:
            self._done = True
            self._breaker._record(outcome, self._epoch)

    def ok(self) -> None:
        self._end(True)

    def started(self) -> None:
        """A stream's first chunk is here. Only its end counts as a success, since it can still break off."""
        if self._epoch == self._breaker._epoch:
            self._breaker._streaming = True

    def suspect(self, tenant: str) -> None:
        """Failed in a way that may be this caller's own doing: a very long answer or a flagged prompt. Counts
        once several tenants met it without a success in between, so no single one can switch it off."""
        if not self._done:
            self._breaker._suspects.add(tenant)
            self._end(False if len(self._breaker._suspects) >= SUSPECT_TENANTS else None)

    def fail(self) -> None:
        self._end(False)

    def release(self) -> None:
        """The call says nothing about health: cancelled, rate limited or a bad request."""
        self._end(None)


class Breaker:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._state = State.CLOSED
        self._window: deque[bool] = deque(maxlen=WINDOW)
        self._opened_at = 0.0
        self._probes_out = self._probes_ok = 0
        self._probed_at = 0.0
        self._streaming = False  # in this half-open phase a stream has started
        self._suspects: set[str] = set()
        self._epoch = 0  # bumped on every state change so a late result from before is ignored

    @property
    def state(self) -> State:
        if self._state is State.OPEN and self._clock() - self._opened_at >= OPEN_SECONDS:
            self._become(State.HALF_OPEN)
        return self._state

    @property
    def retry_in(self) -> float:
        return max(0.0, self._opened_at + OPEN_SECONDS - self._clock()) if self._state is State.OPEN else 0.0

    def available(self) -> bool:
        s = self.state
        return s is State.CLOSED or (
            s is State.HALF_OPEN
            and (self._probes_out + self._probes_ok < PROBES or self._clock() - self._probed_at >= PROBE_WAIT)
        )

    def passable(self) -> bool:
        """Good enough if there is no other provider: it is answering, though no probe has finished yet.
        Otherwise a few long streams would keep a recovered sole provider closed to everybody."""
        return self.available() or (self._state is State.HALF_OPEN and self._streaming)

    def acquire(self) -> Permit:
        assert self.passable()
        if self._state is State.HALF_OPEN:
            self._probes_out += 1
            self._probed_at = self._clock()
        return Permit(self, self._epoch)

    def _become(self, state: State) -> None:
        self._state = state
        self._epoch += 1
        self._window.clear()
        self._streaming = False
        self._suspects.clear()
        self._probes_out = self._probes_ok = 0
        if state is State.OPEN:
            self._opened_at = self._clock()

    def _record(self, outcome: bool | None, epoch: int) -> None:
        if outcome:
            self._suspects.clear()
        if epoch != self._epoch:
            return
        if self._state is State.HALF_OPEN:
            self._probes_out -= 1
            if outcome is False:
                self._become(State.OPEN)
            elif outcome:
                self._probes_ok += 1
                if self._probes_ok >= PROBES:
                    self._become(State.CLOSED)
        elif outcome is not None:
            self._window.append(outcome)
            # Ten failures among the last twenty is 50% whatever the empty slots would have held,
            # so there is no need to wait for a full window before protecting callers.
            if self._window.count(False) >= OPEN_AT_FAILURES:
                self._become(State.OPEN)
