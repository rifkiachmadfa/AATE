"""Persistent Selector state in its own SQLite file (M5b).

One row per pair: the regime and strategy currently active, when a strategy was last
deactivated (the cooldown origin) and the newest candle seen. It survives restarts so a crash
cannot shorten a cooldown. Writes never move ``last_seen_close_time`` backwards. A file that is
not a selector state file (including the candle history and the re-entry state) is refused.
Every storage problem raises ``DataValidationError``; callers treat that as unknown state.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Protocol

from aate.domain.base import DomainModel
from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.types import UtcDatetime, require_utc
from aate.regime import Regime

APPLICATION_ID = 0x41415445  # "AATE"
SCHEMA_VERSION = 1002  # distinct from the candle store (M1) and the re-entry state (1001)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SCHEMA = (
    "CREATE TABLE selector_state (pair TEXT PRIMARY KEY, active_regime TEXT, "
    "active_strategy_id TEXT, last_deactivated_us INTEGER, last_seen_close_us INTEGER NOT NULL)",
)
_TABLES = {"selector_state"}


class SelectorState(DomainModel):
    pair: Pair
    active_regime: Regime | None = None
    active_strategy_id: str | None = None
    last_deactivated_at: UtcDatetime | None = None
    last_seen_close_time: UtcDatetime


class SelectorStateStore(Protocol):
    def load(self, pair: Pair) -> SelectorState | None: ...

    def save(self, state: SelectorState) -> None: ...


def _us(value: datetime) -> int:
    return (require_utc(value) - _EPOCH) // timedelta(microseconds=1)


def _time(value: int | None) -> datetime | None:
    return None if value is None else _EPOCH + timedelta(microseconds=value)


class SqliteSelectorStateStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self._path, isolation_level=None)
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot open selector state: {exc}") from exc
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteSelectorStateStore":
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
            app_id = self._conn.execute("PRAGMA application_id").fetchone()[0]
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0]
                for row in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if app_id == 0 and version == 0 and not tables:
                if self._path != ":memory:":
                    self._conn.execute("PRAGMA journal_mode=WAL")
                with self._transaction():
                    for statement in _SCHEMA:
                        self._conn.execute(statement)
                    self._conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif app_id != APPLICATION_ID or version != SCHEMA_VERSION or not _TABLES <= tables:
                raise DataValidationError(
                    "file is not a supported selector state database; refusing to use it"
                )
            self._conn.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error as exc:
            raise DataValidationError(f"selector state is unusable: {exc}") from exc

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def load(self, pair: Pair) -> SelectorState | None:
        try:
            row = self._conn.execute(
                "SELECT active_regime, active_strategy_id, last_deactivated_us, "
                "last_seen_close_us FROM selector_state WHERE pair = ?",
                (str(pair),),
            ).fetchone()
            if row is None:
                return None
            seen = _time(row[3])
            assert seen is not None
            return SelectorState(
                pair=pair,
                active_regime=None if row[0] is None else Regime(row[0]),
                active_strategy_id=row[1],
                last_deactivated_at=_time(row[2]),
                last_seen_close_time=seen,
            )
        except (sqlite3.Error, ValueError) as exc:
            raise DataValidationError(f"selector state read failed: {exc}") from exc

    def save(self, state: SelectorState) -> None:
        seen = _us(state.last_seen_close_time)
        deactivated = None if state.last_deactivated_at is None else _us(state.last_deactivated_at)
        regime = None if state.active_regime is None else state.active_regime.value
        try:
            with self._transaction():
                row = self._conn.execute(
                    "SELECT last_seen_close_us FROM selector_state WHERE pair = ?",
                    (str(state.pair),),
                ).fetchone()
                if row is not None and row[0] > seen:
                    raise DataValidationError("selector state would move backwards in time")
                self._conn.execute(
                    "INSERT OR REPLACE INTO selector_state (pair, active_regime, "
                    "active_strategy_id, last_deactivated_us, last_seen_close_us) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (str(state.pair), regime, state.active_strategy_id, deactivated, seen),
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"selector state write failed: {exc}") from exc


__all__ = ["SelectorState", "SelectorStateStore", "SqliteSelectorStateStore"]
