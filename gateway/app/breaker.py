"""Circuit breaker: stop calling a provider that keeps failing, then check if it has recovered.

closed     calls go through. FAILURE_LIMIT failures in a row open the breaker.
open       calls are skipped for COOLDOWN_SECONDS.
half-open  after that, one trial call goes through. Success closes the breaker.
           Failure keeps it open for another COOLDOWN_SECONDS.
"""

import time

FAILURE_LIMIT = 5
COOLDOWN_SECONDS = 30.0


class CircuitBreaker:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.failures = 0
        self.retry_at: float | None = None  # None means closed

    def allow(self) -> bool:
        if self.retry_at is None:
            return True
        now = self.clock()
        if now < self.retry_at:
            return False
        # This caller gets the trial. Moving retry_at keeps everyone else out meanwhile. If the
        # trial never reports back (say its client left), another one is allowed later.
        self.retry_at = now + COOLDOWN_SECONDS
        return True

    def success(self) -> None:
        self.failures = 0
        self.retry_at = None

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= FAILURE_LIMIT:
            self.retry_at = self.clock() + COOLDOWN_SECONDS
