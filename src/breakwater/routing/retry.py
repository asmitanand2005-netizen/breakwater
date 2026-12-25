"""How often and how soon to try again."""

import random

MAX_ATTEMPTS = 3
RATIO = 0.10
RESERVE = 25.0
BASE_DELAY = 0.05
MAX_DELAY = 1.0
MAX_WAIT_FOR_RETRY_AFTER = 2.0


class RetryBudget:
    """Every request earns 0.1 of a retry; a retry spends 1.

    Over any period, retries <= 10% of requests + RESERVE. The reserve lets a quiet gateway ride out
    a provider failure until its breaker opens (10 failures); it is per worker process.
    """

    def __init__(self) -> None:
        self.balance = RESERVE

    def earn(self) -> None:
        self.balance = min(RESERVE, self.balance + RATIO)

    def spend(self) -> bool:
        if self.balance < 1:
            return False
        self.balance -= 1
        return True


def backoff(attempt: int) -> float:
    """Full jitter: anywhere from zero to the exponential cap, so retries do not arrive together."""
    return random.uniform(0, min(MAX_DELAY, BASE_DELAY * 2**attempt))
