"""Sliding-window rate limiter. The limit always comes from configuration, never from code."""

import threading
from collections import deque

from aate.exchange.timing import MonotonicClock, Sleeper, SystemMonotonicClock, SystemSleeper

_SECONDS_PER_MINUTE = 60.0


class SlidingWindowRateLimiter:
    """Allows at most ``max_requests`` acquisitions in any ``window_seconds`` window.

    ``acquire`` blocks (via the injected sleeper) until a slot is free, so a caller can never
    exceed the configured limit. Thread-safe.
    """

    def __init__(
        self,
        max_requests: int,
        *,
        window_seconds: float,
        clock: MonotonicClock | None = None,
        sleeper: Sleeper | None = None,
    ) -> None:
        if max_requests <= 0:
            raise ValueError("max_requests must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self._max = max_requests
        self._window = window_seconds
        self._clock: MonotonicClock = clock if clock is not None else SystemMonotonicClock()
        self._sleeper: Sleeper = sleeper if sleeper is not None else SystemSleeper()
        self._stamps: deque[float] = deque()
        self._lock = threading.Lock()

    @classmethod
    def per_minute(
        cls,
        max_requests: int,
        *,
        clock: MonotonicClock | None = None,
        sleeper: Sleeper | None = None,
    ) -> "SlidingWindowRateLimiter":
        return cls(max_requests, window_seconds=_SECONDS_PER_MINUTE, clock=clock, sleeper=sleeper)

    def _try_take(self) -> float:
        """Return 0.0 if a slot was taken, otherwise the seconds to wait before retrying."""
        with self._lock:
            now = self._clock.now()
            cutoff = now - self._window
            while self._stamps and self._stamps[0] <= cutoff:
                self._stamps.popleft()
            if len(self._stamps) < self._max:
                self._stamps.append(now)
                return 0.0
            return max(self._stamps[0] + self._window - now, 0.0)

    def acquire(self) -> None:
        while True:
            wait = self._try_take()
            if wait <= 0.0:
                return
            self._sleeper.sleep(wait)
