import threading

import pytest
from conftest import FakeTime

from aate.exchange import SlidingWindowRateLimiter
from aate.exchange.timing import SystemMonotonicClock, SystemSleeper, SystemWallClock


def test_allows_up_to_limit_without_sleeping(fake_time: FakeTime) -> None:
    limiter = SlidingWindowRateLimiter.per_minute(3, clock=fake_time, sleeper=fake_time)
    for _ in range(3):
        limiter.acquire()
    assert fake_time.sleeps == []


def test_blocks_until_oldest_slot_expires(fake_time: FakeTime) -> None:
    limiter = SlidingWindowRateLimiter.per_minute(2, clock=fake_time, sleeper=fake_time)
    limiter.acquire()  # t=1000
    fake_time.t += 10
    limiter.acquire()  # t=1010
    limiter.acquire()  # must wait until 1000 + 60
    assert fake_time.sleeps == [pytest.approx(50.0)]
    assert fake_time.t == pytest.approx(1060.0)


def test_never_exceeds_limit_in_any_window(fake_time: FakeTime) -> None:
    limit = 5
    limiter = SlidingWindowRateLimiter.per_minute(limit, clock=fake_time, sleeper=fake_time)
    stamps: list[float] = []
    for _ in range(23):
        limiter.acquire()
        stamps.append(fake_time.t)
    for i, start in enumerate(stamps):
        in_window = [s for s in stamps[i:] if s < start + 60.0]
        assert len(in_window) <= limit


def test_window_slides_after_idle(fake_time: FakeTime) -> None:
    limiter = SlidingWindowRateLimiter.per_minute(1, clock=fake_time, sleeper=fake_time)
    limiter.acquire()
    fake_time.t += 61
    limiter.acquire()
    assert fake_time.sleeps == []


def test_custom_window(fake_time: FakeTime) -> None:
    limiter = SlidingWindowRateLimiter(1, window_seconds=5, clock=fake_time, sleeper=fake_time)
    limiter.acquire()
    limiter.acquire()
    assert fake_time.sleeps == [pytest.approx(5.0)]


@pytest.mark.parametrize(
    "kwargs", [{"max_requests": 0, "window_seconds": 1}, {"max_requests": 1, "window_seconds": 0}]
)
def test_invalid_configuration_rejected(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        SlidingWindowRateLimiter(**kwargs)  # type: ignore[arg-type]


def test_thread_safety_smoke() -> None:
    limiter = SlidingWindowRateLimiter(1000, window_seconds=60)
    done: list[int] = []

    def work() -> None:
        for _ in range(50):
            limiter.acquire()
        done.append(1)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(done) == 4


def test_system_time_sources_work() -> None:
    assert SystemMonotonicClock().now() >= 0
    SystemSleeper().sleep(0)
    assert SystemWallClock().utcnow().utcoffset() is not None
