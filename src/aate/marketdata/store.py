"""Local candle history in SQLite (M1).

Design rules (fail-closed):
- Only CLOSED candles are persisted; ``upsert_candles`` takes the instant ``at`` and rejects any
  candle that is not complete at ``at``. A forming candle must never be stored, because stored
  history is treated as immutable.
- History is immutable: re-inserting an identical candle is a no-op, but a candle that differs
  from the stored one for the same (pair, timeframe, open_time) raises ``DataValidationError``
  and the whole batch is rolled back. Resolve it deliberately with ``purge``.
- Prices and volumes are stored as TEXT (exact Decimal); timestamps as integer UTC epoch seconds.
- All SQL is parameterized. The schema version lives in ``PRAGMA user_version``; an unknown
  database or a different version aborts instead of being touched.
"""

import sqlite3
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import TracebackType
from typing import Protocol

from aate.domain.base import DomainModel
from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, Timeframe
from aate.domain.types import UtcDatetime

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE candles (
    pair        TEXT    NOT NULL,
    timeframe   TEXT    NOT NULL,
    open_time   INTEGER NOT NULL,
    open        TEXT    NOT NULL,
    high        TEXT    NOT NULL,
    low         TEXT    NOT NULL,
    close       TEXT    NOT NULL,
    volume      TEXT    NOT NULL,
    PRIMARY KEY (pair, timeframe, open_time)
) WITHOUT ROWID;
"""


class Gap(DomainModel):
    """A run of missing candles. ``first_missing``/``last_missing`` are open times (inclusive)."""

    first_missing: UtcDatetime
    last_missing: UtcDatetime
    missing_count: int


class CandleStore(Protocol):
    def upsert_candles(self, candles: Sequence[Candle], *, at: datetime) -> int:
        """Persist closed candles atomically. Returns the number of NEW rows."""
        ...

    def load(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Candle, ...]:
        """Candles with ``start <= open_time <= end`` in ascending order."""
        ...

    def load_latest(
        self, pair: Pair, timeframe: Timeframe, *, limit: int, open_time_max: datetime
    ) -> tuple[Candle, ...]:
        """Up to ``limit`` newest candles with ``open_time <= open_time_max``, ascending."""
        ...

    def latest_open_time(self, pair: Pair, timeframe: Timeframe) -> datetime | None: ...

    def find_gaps(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Gap, ...]: ...


def _require_aware(name: str, value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"'{name}' must be timezone-aware")
    return value.astimezone(UTC)


def _epoch(value: datetime) -> int:
    return int(value.timestamp())


def _from_epoch(value: int) -> datetime:
    return datetime.fromtimestamp(value, tz=UTC)


class SqliteCandleStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self._path)
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot open candle store: {exc}") from exc
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteCandleStore":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _init_schema(self) -> None:
        try:
            version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            tables = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            if version == 0 and not tables:
                if self._path != ":memory:":
                    self._conn.execute("PRAGMA journal_mode=WAL")
                with self._conn:
                    self._conn.executescript(_SCHEMA)
                    self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise DataValidationError(
                    f"candle store has schema version {version}, expected {SCHEMA_VERSION}; "
                    "refusing to use an unknown database"
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"candle store is unusable: {exc}") from exc

    # ------------------------------------------------------------ write

    def upsert_candles(self, candles: Sequence[Candle], *, at: datetime) -> int:
        at = _require_aware("at", at)
        if not candles:
            return 0
        first = candles[0]
        for index, candle in enumerate(candles):
            if candle.pair != first.pair or candle.timeframe != first.timeframe:
                raise DataValidationError(f"candle {index}: batch mixes pairs or timeframes")
            if not candle.is_closed(at):
                raise DataValidationError(
                    f"candle {index} at {candle.open_time.isoformat()}: not closed at "
                    f"{at.isoformat()}; only closed candles may be stored"
                )
            if candle.open_time.microsecond != 0:
                raise DataValidationError(
                    f"candle {index}: open_time has sub-second precision; refusing lossy storage"
                )
        times = [_epoch(c.open_time) for c in candles]
        if len(set(times)) != len(times):
            raise DataValidationError("batch contains duplicate open_time values")
        pair_id, tf = first.pair.id, first.timeframe.value
        try:
            with self._conn:  # one transaction: commit on success, roll back on any exception
                existing = {
                    row[0]: row[1:]
                    for row in self._conn.execute(
                        "SELECT open_time, open, high, low, close, volume FROM candles "
                        "WHERE pair=? AND timeframe=? AND open_time BETWEEN ? AND ?",
                        (pair_id, tf, min(times), max(times)),
                    )
                }
                new_rows: list[tuple[str, str, int, str, str, str, str, str]] = []
                for candle, epoch in zip(candles, times, strict=True):
                    stored = existing.get(epoch)
                    if stored is None:
                        new_rows.append(
                            (
                                pair_id,
                                tf,
                                epoch,
                                str(candle.open),
                                str(candle.high),
                                str(candle.low),
                                str(candle.close),
                                str(candle.volume),
                            )
                        )
                        continue
                    if _parse_ohlcv(stored) != (
                        candle.open,
                        candle.high,
                        candle.low,
                        candle.close,
                        candle.volume,
                    ):
                        raise DataValidationError(
                            f"{pair_id} {tf} {candle.open_time.isoformat()}: candle differs from "
                            "stored history (history is immutable); investigate, then purge"
                        )
                self._conn.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?)", new_rows)
        except sqlite3.Error as exc:
            raise DataValidationError(f"candle store write failed: {exc}") from exc
        return len(new_rows)

    def purge(self, pair: Pair, timeframe: Timeframe) -> int:
        """Delete all stored candles for one pair/timeframe. Returns rows deleted."""
        try:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM candles WHERE pair=? AND timeframe=?",
                    (pair.id, timeframe.value),
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"candle store purge failed: {exc}") from exc
        return cur.rowcount

    # ------------------------------------------------------------ read

    def _rows_to_candles(
        self, pair: Pair, timeframe: Timeframe, rows: Iterable[tuple[int, str, str, str, str, str]]
    ) -> tuple[Candle, ...]:
        candles: list[Candle] = []
        for row in rows:
            try:
                o, h, low, c, v = _parse_ohlcv(row[1:])
                candles.append(
                    Candle(
                        pair=pair,
                        timeframe=timeframe,
                        open_time=_from_epoch(row[0]),
                        open=o,
                        high=h,
                        low=low,
                        close=c,
                        volume=v,
                    )
                )
            except (ValueError, OverflowError, OSError) as exc:
                raise DataValidationError(
                    f"corrupt stored candle {pair.id} {timeframe.value} at epoch {row[0]}"
                ) from exc
        return tuple(candles)

    def load(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Candle, ...]:
        start, end = _require_aware("start", start), _require_aware("end", end)
        try:
            rows = self._conn.execute(
                "SELECT open_time, open, high, low, close, volume FROM candles "
                "WHERE pair=? AND timeframe=? AND open_time BETWEEN ? AND ? ORDER BY open_time",
                (pair.id, timeframe.value, _epoch(start), _epoch(end)),
            ).fetchall()
        except sqlite3.Error as exc:
            raise DataValidationError(f"candle store read failed: {exc}") from exc
        return self._rows_to_candles(pair, timeframe, rows)

    def load_latest(
        self, pair: Pair, timeframe: Timeframe, *, limit: int, open_time_max: datetime
    ) -> tuple[Candle, ...]:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        open_time_max = _require_aware("open_time_max", open_time_max)
        try:
            rows = self._conn.execute(
                "SELECT open_time, open, high, low, close, volume FROM candles "
                "WHERE pair=? AND timeframe=? AND open_time <= ? "
                "ORDER BY open_time DESC LIMIT ?",
                (pair.id, timeframe.value, _epoch(open_time_max), limit),
            ).fetchall()
        except sqlite3.Error as exc:
            raise DataValidationError(f"candle store read failed: {exc}") from exc
        return self._rows_to_candles(pair, timeframe, reversed(rows))

    def latest_open_time(self, pair: Pair, timeframe: Timeframe) -> datetime | None:
        try:
            row = self._conn.execute(
                "SELECT MAX(open_time) FROM candles WHERE pair=? AND timeframe=?",
                (pair.id, timeframe.value),
            ).fetchone()
        except sqlite3.Error as exc:
            raise DataValidationError(f"candle store read failed: {exc}") from exc
        return None if row[0] is None else _from_epoch(row[0])

    def find_gaps(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Gap, ...]:
        """Missing candles BETWEEN stored candles inside ``[start, end]``.

        Candles before the first or after the last stored candle are not reported as gaps.
        """
        step = int(timeframe.duration.total_seconds())
        times = [c.open_time for c in self.load(pair, timeframe, start=start, end=end)]
        gaps: list[Gap] = []
        for prev, cur in zip(times, times[1:], strict=False):
            delta = _epoch(cur) - _epoch(prev)
            if delta % step != 0:
                raise DataValidationError(
                    f"{pair.id} {timeframe.value}: stored candles at {prev.isoformat()} and "
                    f"{cur.isoformat()} are not on a common {step}s grid"
                )
            if delta > step:
                missing = delta // step - 1
                first = prev + timedelta(seconds=step)
                gaps.append(
                    Gap(
                        first_missing=first,
                        last_missing=first + timedelta(seconds=step * (missing - 1)),
                        missing_count=missing,
                    )
                )
        return tuple(gaps)


def _parse_ohlcv(values: Sequence[str]) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    try:
        o, h, low, c, v = (Decimal(x) for x in values)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("stored value is not a decimal") from exc
    return o, h, low, c, v
