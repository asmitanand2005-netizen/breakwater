"""What one worker knows about one deployment (a model at a provider)."""

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from breakwater.routing.breaker import Breaker

TTFT_WINDOW = 100
TTFT_MAX_AGE = 300.0
MAX_AVOID = 30.0


class MovingP95:
    """p95 of recent samples. Old ones expire, so a provider that was once slow gets tried again."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._samples: deque[tuple[float, float]] = deque(maxlen=TTFT_WINDOW)
        self._cached: float | None = None

    def add(self, seconds: float) -> None:
        self._samples.append((self._clock(), seconds))
        self._cached = None

    def value(self) -> float | None:
        oldest = self._clock() - TTFT_MAX_AGE
        while self._samples and self._samples[0][0] < oldest:
            self._samples.popleft()
            self._cached = None
        if not self._samples:
            return None
        if self._cached is None:
            ordered = sorted(s for _, s in self._samples)
            self._cached = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]
        return self._cached


class RequestQuota:
    """Optional requests-per-minute cap we set for a provider, to stay inside its free tier.

    A sliding window, not a token bucket: a bucket would allow up to twice the cap in one minute.
    """

    def __init__(self, rpm: int | None, clock: Callable[[], float] = time.monotonic) -> None:
        self._rpm, self._clock = rpm, clock
        self._sent: deque[float] = deque()

    def available(self) -> bool:
        if self._rpm is None:
            return True
        while self._sent and self._sent[0] <= self._clock() - 60:
            self._sent.popleft()
        return len(self._sent) < self._rpm

    def available_in(self) -> float:
        if self.available():
            return 0.0
        return self._sent[0] + 60 - self._clock() if self._sent else 60.0

    def take(self) -> None:
        if self._rpm is not None:
            self._sent.append(self._clock())


@dataclass
class Health:
    breaker: Breaker = field(default_factory=Breaker)
    ttft: MovingP95 = field(default_factory=MovingP95)
    quota: RequestQuota = field(default_factory=lambda: RequestQuota(None))
    limited_until: float = 0.0  # set from a 429's Retry-After
    avoid_until: float = 0.0  # skipped if another provider is there to take the request
    _strikes: int = 0

    def rate_limited(self, now: float, wait: float) -> None:
        """Avoided for 1, 2, 4 ... 30 s while it keeps refusing, whatever short wait it suggests."""
        self.limited_until = now + wait
        if now >= self.avoid_until:  # refusals of requests sent at the same time count once
            self.avoid_until = now + min(MAX_AVOID, 2.0**self._strikes)
            self._strikes = min(self._strikes + 1, 5)

    def answered(self) -> None:
        self._strikes = 0

    def usable(self, now: float, last_resort: bool = False) -> bool:
        breaker = self.breaker.passable() if last_resort else self.breaker.available()
        return now >= self.limited_until and self.quota.available() and breaker

    def usable_in(self, now: float) -> float:
        return max(self.limited_until - now, self.breaker.retry_in, self.quota.available_in(), 0.0)
