import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import BTC, ETH, NOW, T_OPEN, TF, candle, candle_run

from aate.domain import DataValidationError, Timeframe
from aate.marketdata import SqliteCandleStore
from aate.marketdata.store import SCHEMA_VERSION


@pytest.fixture
def store() -> SqliteCandleStore:
    with SqliteCandleStore(":memory:") as s:
        yield s  # type: ignore[misc]


def test_roundtrip_preserves_exact_decimals(store: SqliteCandleStore) -> None:
    c = candle(T_OPEN, volume="0.00000001", close="10.5")
    assert store.upsert_candles([c], at=NOW) == 1
    [back] = store.load(BTC, TF, start=T_OPEN, end=T_OPEN)
    assert back == c
    assert back.volume == Decimal("0.00000001")
    assert back.open_time.tzinfo is not None and back.open_time == T_OPEN


def test_rejects_candle_that_is_not_closed(store: SqliteCandleStore) -> None:
    forming = candle(datetime(2026, 12, 8, 10, 0, tzinfo=UTC))  # closes 10:15 > NOW
    with pytest.raises(DataValidationError, match="not closed"):
        store.upsert_candles([forming], at=NOW)
    assert store.latest_open_time(BTC, TF) is None


def test_candle_closing_exactly_at_now_is_closed(store: SqliteCandleStore) -> None:
    c = candle(T_OPEN)
    assert store.upsert_candles([c], at=c.close_time) == 1


def test_unclosed_candle_in_batch_rejects_whole_batch(store: SqliteCandleStore) -> None:
    run = candle_run(T_OPEN, 17)  # last one (10:00) is still forming at NOW
    with pytest.raises(DataValidationError):
        store.upsert_candles(run, at=NOW)
    assert store.latest_open_time(BTC, TF) is None


def test_reinserting_identical_candles_is_a_noop(store: SqliteCandleStore) -> None:
    run = candle_run(T_OPEN, 5)
    assert store.upsert_candles(run, at=NOW) == 5
    assert store.upsert_candles(run, at=NOW) == 0
    assert store.upsert_candles(run + candle_run(T_OPEN + 5 * TF.duration, 2), at=NOW) == 2


def test_conflicting_candle_raises_and_rolls_back_batch(store: SqliteCandleStore) -> None:
    store.upsert_candles(candle_run(T_OPEN, 3), at=NOW)
    revised = candle(T_OPEN + TF.duration, close="12")
    extra = candle(T_OPEN + 3 * TF.duration)
    with pytest.raises(DataValidationError, match="differs from stored"):
        store.upsert_candles([extra, revised], at=NOW)
    assert store.latest_open_time(BTC, TF) == T_OPEN + 2 * TF.duration  # extra not stored
    [kept] = store.load(BTC, TF, start=T_OPEN + TF.duration, end=T_OPEN + TF.duration)
    assert str(kept.close) == "11"


def test_numerically_equal_decimals_are_not_a_conflict(store: SqliteCandleStore) -> None:
    store.upsert_candles([candle(T_OPEN, close="11")], at=NOW)
    assert store.upsert_candles([candle(T_OPEN, close="11.0")], at=NOW) == 0


def test_batch_validation(store: SqliteCandleStore) -> None:
    a, b = candle(T_OPEN), candle(T_OPEN + TF.duration, pair=ETH)
    with pytest.raises(DataValidationError, match="mixes"):
        store.upsert_candles([a, b], at=NOW)
    with pytest.raises(DataValidationError, match="duplicate"):
        store.upsert_candles([a, a], at=NOW)
    sub_second = candle(T_OPEN + timedelta(microseconds=5))
    with pytest.raises(DataValidationError, match="sub-second"):
        store.upsert_candles([sub_second], at=NOW)
    assert store.upsert_candles([], at=NOW) == 0


def test_naive_datetimes_are_rejected(store: SqliteCandleStore) -> None:
    naive = datetime(2026, 12, 8, 10, 0)
    with pytest.raises(ValueError):
        store.upsert_candles([candle(T_OPEN)], at=naive)
    with pytest.raises(ValueError):
        store.load(BTC, TF, start=naive, end=NOW)
    with pytest.raises(ValueError):
        store.load_latest(BTC, TF, limit=1, open_time_max=naive)


def test_series_are_isolated_by_pair_and_timeframe(store: SqliteCandleStore) -> None:
    store.upsert_candles(candle_run(T_OPEN, 3), at=NOW)
    store.upsert_candles(candle_run(T_OPEN, 2, pair=ETH), at=NOW)
    store.upsert_candles(candle_run(T_OPEN, 1, tf=Timeframe.H1), at=NOW)
    far = T_OPEN + timedelta(days=1)
    assert len(store.load(BTC, TF, start=T_OPEN, end=far)) == 3
    assert len(store.load(ETH, TF, start=T_OPEN, end=far)) == 2
    assert len(store.load(BTC, Timeframe.H1, start=T_OPEN, end=far)) == 1


def test_load_is_ascending_and_inclusive(store: SqliteCandleStore) -> None:
    store.upsert_candles(candle_run(T_OPEN, 6), at=NOW)
    got = store.load(BTC, TF, start=T_OPEN + TF.duration, end=T_OPEN + 3 * TF.duration)
    assert [c.open_time for c in got] == [T_OPEN + i * TF.duration for i in (1, 2, 3)]


def test_load_latest_limit_cap_and_order(store: SqliteCandleStore) -> None:
    store.upsert_candles(candle_run(T_OPEN, 10), at=NOW)
    got = store.load_latest(BTC, TF, limit=3, open_time_max=T_OPEN + 7 * TF.duration)
    assert [c.open_time for c in got] == [T_OPEN + i * TF.duration for i in (5, 6, 7)]
    assert store.load_latest(ETH, TF, limit=3, open_time_max=NOW) == ()
    with pytest.raises(ValueError):
        store.load_latest(BTC, TF, limit=0, open_time_max=NOW)


def test_latest_open_time(store: SqliteCandleStore) -> None:
    assert store.latest_open_time(BTC, TF) is None
    store.upsert_candles(candle_run(T_OPEN, 4), at=NOW)
    assert store.latest_open_time(BTC, TF) == T_OPEN + 3 * TF.duration


def test_find_gaps(store: SqliteCandleStore) -> None:
    run = candle_run(T_OPEN, 10)
    present = [c for i, c in enumerate(run) if i not in (3, 4, 7)]
    store.upsert_candles(present, at=NOW)
    gaps = store.find_gaps(BTC, TF, start=T_OPEN, end=T_OPEN + 20 * TF.duration)
    assert [(g.first_missing, g.last_missing, g.missing_count) for g in gaps] == [
        (T_OPEN + 3 * TF.duration, T_OPEN + 4 * TF.duration, 2),
        (T_OPEN + 7 * TF.duration, T_OPEN + 7 * TF.duration, 1),
    ]


def test_find_gaps_empty_when_contiguous_or_no_data(store: SqliteCandleStore) -> None:
    far = T_OPEN + timedelta(days=1)
    assert store.find_gaps(BTC, TF, start=T_OPEN, end=far) == ()
    store.upsert_candles(candle_run(T_OPEN, 5), at=NOW)
    assert store.find_gaps(BTC, TF, start=T_OPEN, end=far) == ()


def test_find_gaps_rejects_misaligned_grid(store: SqliteCandleStore) -> None:
    store.upsert_candles([candle(T_OPEN), candle(T_OPEN + timedelta(minutes=20))], at=NOW)
    with pytest.raises(DataValidationError, match="grid"):
        store.find_gaps(BTC, TF, start=T_OPEN, end=NOW)


def test_purge(store: SqliteCandleStore) -> None:
    store.upsert_candles(candle_run(T_OPEN, 3), at=NOW)
    store.upsert_candles(candle_run(T_OPEN, 2, pair=ETH), at=NOW)
    assert store.purge(BTC, TF) == 3
    assert store.latest_open_time(BTC, TF) is None
    assert store.latest_open_time(ETH, TF) is not None


def test_persists_across_reopen_and_creates_parent_dirs(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "dir" / "h.sqlite"
    with SqliteCandleStore(path) as s:
        s.upsert_candles(candle_run(T_OPEN, 4), at=NOW)
    with SqliteCandleStore(path) as s:
        assert len(s.load(BTC, TF, start=T_OPEN, end=NOW)) == 4


def test_unknown_database_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "other.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE something_else (x INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(DataValidationError, match="schema version"):
        SqliteCandleStore(path)


def test_wrong_schema_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "v.sqlite"
    SqliteCandleStore(path).close()
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    with pytest.raises(DataValidationError, match="schema version"):
        SqliteCandleStore(path)


def test_corrupt_stored_value_fails_closed_on_read(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    with SqliteCandleStore(path) as s:
        s.upsert_candles([candle(T_OPEN)], at=NOW)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE candles SET close = 'garbage'")
    conn.commit()
    conn.close()
    with SqliteCandleStore(path) as s, pytest.raises(DataValidationError, match="corrupt"):
        s.load(BTC, TF, start=T_OPEN, end=NOW)


def test_stored_candle_violating_ohlc_fails_closed_on_read(tmp_path: Path) -> None:
    path = tmp_path / "o.sqlite"
    with SqliteCandleStore(path) as s:
        s.upsert_candles([candle(T_OPEN)], at=NOW)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE candles SET low = '99'")  # low above high
    conn.commit()
    conn.close()
    with SqliteCandleStore(path) as s, pytest.raises(DataValidationError, match="corrupt"):
        s.load(BTC, TF, start=T_OPEN, end=NOW)
