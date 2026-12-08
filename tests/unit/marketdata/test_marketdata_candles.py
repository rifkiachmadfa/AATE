from datetime import timedelta

import pytest
from conftest import (
    BTC,
    ETH,
    NOW,
    T_OPEN,
    TF,
    FakeClock,
    FakeSource,
    candle,
    candle_run,
    history_provider,
)

from aate.domain import (
    DataValidationError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
)
from aate.marketdata import CandleService, SqliteCandleStore, closed_only

SKEW = timedelta(seconds=20)


def _service(
    source: FakeSource,
    store: SqliteCandleStore,
    clock: FakeClock,
    *,
    per_request: int = 500,
    lookback: int = 8,
) -> CandleService:
    return CandleService(
        source,
        store,
        clock,
        max_candles_per_request=per_request,
        history_lookback_candles=lookback,
        max_clock_skew=SKEW,
    )


@pytest.fixture
def store() -> SqliteCandleStore:
    with SqliteCandleStore(":memory:") as s:
        yield s  # type: ignore[misc]


# 06:00 .. 10:00 inclusive: 17 candles; the 10:00 one is still forming at NOW (10:07:30)
def _exchange(source: FakeSource, n: int = 17) -> list:
    run = candle_run(T_OPEN, n)
    source.candle_provider = history_provider({(BTC, TF): run})
    return run


def test_closed_only_drops_forming_candle() -> None:
    run = candle_run(T_OPEN, 17)
    got = closed_only(run, NOW)
    assert len(got) == 16 and got[-1].open_time == T_OPEN + 15 * TF.duration
    with pytest.raises(ValueError):
        closed_only(run, NOW.replace(tzinfo=None))


def test_constructor_validation(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    for bad in ({"per_request": 0}, {"lookback": 0}):
        with pytest.raises(ValueError):
            _service(source, store, clock, **bad)
    with pytest.raises(ValueError):
        CandleService(
            source, store, clock,
            max_candles_per_request=1, history_lookback_candles=1, max_clock_skew=timedelta(0),
        )  # fmt: skip


def test_first_sync_stores_closed_candles_only(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _exchange(source)
    result = _service(source, store, clock).sync(BTC, TF, now=NOW)
    assert result.ok and result.new_candles == 7  # 08:15 .. 09:45
    assert store.latest_open_time(BTC, TF) == T_OPEN + 15 * TF.duration  # 09:45, not 10:00
    # first request starts at the lookback floor
    assert source.candle_calls[0][2] == NOW - 8 * TF.duration


def test_incremental_sync_overlaps_one_candle_and_adds_only_new(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _exchange(source)
    service = _service(source, store, clock)
    service.sync(BTC, TF, now=NOW)
    later = NOW + timedelta(minutes=15)  # 10:22:30 -> the 10:00 candle is now closed
    source.candle_calls.clear()
    result = service.sync(BTC, TF, now=later)
    assert result.new_candles == 1
    assert source.candle_calls[0][2] == T_OPEN + 15 * TF.duration  # re-requests newest stored
    assert store.latest_open_time(BTC, TF) == T_OPEN + 16 * TF.duration


def test_sync_with_nothing_new_is_a_noop(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _exchange(source)
    service = _service(source, store, clock)
    service.sync(BTC, TF, now=NOW)
    assert service.sync(BTC, TF, now=NOW).new_candles == 0


def test_sync_chunks_requests_and_stores_contiguous_history(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _exchange(source)
    service = _service(source, store, clock, per_request=4, lookback=16)
    result = service.sync(BTC, TF, now=NOW)
    assert result.new_candles == 15  # 06:15 .. 09:45
    assert len(source.candle_calls) == 4
    for call, nxt in zip(source.candle_calls, source.candle_calls[1:], strict=False):
        assert call[3] == nxt[2]  # chunks are back to back
        assert call[3] - call[2] <= 4 * TF.duration
    assert source.candle_calls[-1][3] == NOW
    assert store.find_gaps(BTC, TF, start=T_OPEN, end=NOW) == ()


def test_resume_start_is_bounded_by_lookback(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    store.upsert_candles(candle_run(T_OPEN, 1), at=NOW)  # stale: only 06:00 stored
    _exchange(source)
    _service(source, store, clock, lookback=4).sync(BTC, TF, now=NOW)
    assert source.candle_calls[0][2] == NOW - 4 * TF.duration  # not 06:00


def test_exchange_side_revision_of_history_is_detected(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    run = _exchange(source)
    service = _service(source, store, clock)
    service.sync(BTC, TF, now=NOW)
    run[15] = candle(T_OPEN + 15 * TF.duration, close="12")  # 09:45 silently revised
    with pytest.raises(DataValidationError, match="differs from stored"):
        service.sync(BTC, TF, now=NOW + timedelta(minutes=15))


def test_sync_propagates_exchange_errors(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    source.candle_errors[BTC] = ExchangeProtocolError("boom")
    with pytest.raises(ExchangeProtocolError):
        _service(source, store, clock).sync(BTC, TF, now=NOW)
    assert store.latest_open_time(BTC, TF) is None


# ------------------------------------------------------------------ exchange_now / sync_many


def test_exchange_now_returns_server_time_within_skew(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    clock.now = NOW + timedelta(seconds=19)
    assert _service(source, store, clock).exchange_now() == NOW


def test_exchange_now_rejects_skewed_local_clock(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    clock.now = NOW + timedelta(seconds=21)
    with pytest.raises(DataValidationError, match="clock"):
        _service(source, store, clock).exchange_now()
    clock.now = NOW - timedelta(seconds=21)  # behind is just as bad
    with pytest.raises(DataValidationError, match="clock"):
        _service(source, store, clock).exchange_now()


def test_sync_many_aborts_when_time_cannot_be_verified(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _exchange(source)
    clock.now = NOW + timedelta(minutes=5)
    with pytest.raises(DataValidationError):
        _service(source, store, clock).sync_many([BTC], [TF])
    assert source.candle_calls == []


def test_sync_many_isolates_per_item_failures(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _exchange(source)
    source.candle_errors[ETH] = ExchangeProtocolError("bad payload")
    results = _service(source, store, clock).sync_many([BTC, ETH], [TF])
    by_pair = {r.pair: r for r in results}
    assert by_pair[BTC].ok and by_pair[BTC].new_candles == 7
    assert not by_pair[ETH].ok and "ExchangeProtocolError" in (by_pair[ETH].error or "")


def test_sync_many_rate_limit_aborts_remaining_items(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    source.candle_errors[BTC] = ExchangeRateLimitError("429")
    source.candle_provider = history_provider({(ETH, TF): candle_run(T_OPEN, 17, pair=ETH)})
    results = _service(source, store, clock).sync_many([BTC, ETH], [TF])
    assert [r.ok for r in results] == [False, False]
    assert "rate limit" in (results[1].error or "")
    assert [c[0] for c in source.candle_calls] == [BTC]  # ETH was never requested


# ------------------------------------------------------------------ get_closed_candles


def _filled_store(store: SqliteCandleStore, n: int = 16) -> None:
    store.upsert_candles(candle_run(T_OPEN, n), at=NOW)  # 06:00 .. 09:45


def test_get_closed_candles_returns_newest_contiguous_window(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _filled_store(store)
    got = _service(source, store, clock).get_closed_candles(BTC, TF, count=8, now=NOW)
    assert len(got) == 8 and got[-1].open_time == T_OPEN + 15 * TF.duration
    assert all(c.is_closed(NOW) for c in got)


def test_get_closed_candles_never_returns_a_candle_still_forming_at_now(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _filled_store(store)
    # a later run stored the 10:00 candle; at NOW (10:07:30) it must stay invisible (no look-ahead)
    store.upsert_candles([candle(T_OPEN + 16 * TF.duration)], at=NOW + timedelta(hours=1))
    got = _service(source, store, clock).get_closed_candles(BTC, TF, count=3, now=NOW)
    assert got[-1].open_time == T_OPEN + 15 * TF.duration


def test_get_closed_candles_needs_enough_history(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _filled_store(store, 5)
    with pytest.raises(DataValidationError, match="need 20"):
        _service(source, store, clock).get_closed_candles(BTC, TF, count=20, now=NOW)


def test_get_closed_candles_fails_on_a_gap_in_the_window(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    run = candle_run(T_OPEN, 16)
    store.upsert_candles([c for i, c in enumerate(run) if i != 12], at=NOW)
    service = _service(source, store, clock)
    with pytest.raises(DataValidationError, match="gap"):
        service.get_closed_candles(BTC, TF, count=8, now=NOW)
    # a window that stays after the gap is fine
    assert len(service.get_closed_candles(BTC, TF, count=3, now=NOW)) == 3


def test_get_closed_candles_fails_on_zero_volume(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    run = candle_run(T_OPEN, 15) + [candle(T_OPEN + 15 * TF.duration, volume="0")]
    store.upsert_candles(run, at=NOW)
    with pytest.raises(DataValidationError, match="zero volume"):
        _service(source, store, clock).get_closed_candles(BTC, TF, count=4, now=NOW)


def test_get_closed_candles_fails_when_history_is_stale(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    _filled_store(store)
    service = _service(source, store, clock)
    # 09:45 candle closed at 10:00; at 10:15 the 10:00 candle should exist already
    with pytest.raises(DataValidationError, match="stale"):
        service.get_closed_candles(BTC, TF, count=4, now=NOW + timedelta(minutes=8))
    # exactly one step after the newest close is already stale; just before it is fine
    ok_now = T_OPEN + 16 * TF.duration + TF.duration - timedelta(seconds=1)
    assert service.get_closed_candles(BTC, TF, count=4, now=ok_now)


def test_get_closed_candles_rejects_bad_count(
    source: FakeSource, store: SqliteCandleStore, clock: FakeClock
) -> None:
    with pytest.raises(ValueError):
        _service(source, store, clock).get_closed_candles(BTC, TF, count=0, now=NOW)
