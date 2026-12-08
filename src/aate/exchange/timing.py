"""Injectable time sources so rate limiting, retries and staleness checks are deterministic."""

import time
from datetime import UTC, datetime
from typing import Protocol


class MonotonicClock(Protocol):
    def now(self) -> float:
        """Monotonic seconds (not wall time)."""
        ...


class Sleeper(Protocol):
    def sleep(self, seconds: float) -> None: ...


class WallClock(Protocol):
    def utcnow(self) -> datetime:
        """Timezone-aware current UTC time."""
        ...


class SystemMonotonicClock:
    def now(self) -> float:
        return time.monotonic()


class SystemSleeper:
    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class SystemWallClock:
    def utcnow(self) -> datetime:
        return datetime.now(UTC)
