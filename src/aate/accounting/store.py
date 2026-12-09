"""SQLite persistence for the PnL tracker (M7a): a restart mid-day must not reset the breaker.

One row, replaced atomically (cost basis, seen fills and day baseline always agree). A file that
is not this store, or an unreadable row, raises ``DataValidationError`` (fail-closed at startup).
"""

import sqlite3
from pathlib import Path
from types import TracebackType

from aate.accounting.tracker import TrackerState
from aate.domain.errors import DataValidationError

APPLICATION_ID = 0x41415445  # "AATE"
SCHEMA_VERSION = 1003  # distinct from candle (1), re-entry (1001), selector/execution (1002)
_SCHEMA = "CREATE TABLE state (id INTEGER PRIMARY KEY CHECK (id = 1), body TEXT NOT NULL)"


class SqliteAccountingStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self._path, isolation_level=None)
            self._init_schema()
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot open accounting state: {exc}") from exc
        except DataValidationError:
            self._conn.close()
            raise

    def _init_schema(self) -> None:
        app_id = self._conn.execute("PRAGMA application_id").fetchone()[0]
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if app_id == 0 and version == 0 and not tables:
            if self._path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(_SCHEMA)
            self._conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.execute("COMMIT")
        elif app_id != APPLICATION_ID or version != SCHEMA_VERSION or tables != {"state"}:
            raise DataValidationError("file is not a supported accounting state database")
        self._conn.execute("PRAGMA synchronous=FULL")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteAccountingStore":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def save(self, state: TrackerState) -> None:
        try:
            self._conn.execute(
                "INSERT INTO state (id, body) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET body = excluded.body",
                (state.model_dump_json(),),
            )
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot persist accounting state: {exc}") from exc

    def load(self) -> TrackerState | None:
        try:
            row = self._conn.execute("SELECT body FROM state WHERE id = 1").fetchone()
            return None if row is None else TrackerState.model_validate_json(row[0])
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot read accounting state: {exc}") from exc
        except ValueError as exc:
            raise DataValidationError("stored accounting state is unreadable") from exc
