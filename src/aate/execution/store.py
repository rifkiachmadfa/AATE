"""Persistent orders and positions in their own SQLite file (M3c/M3d).

Closes the M3b gap (ledger was in memory only). Every order transition is written BEFORE the
network call it precedes, so after a crash the file says "this was sent" and reconciliation can
find the order; nothing is ever re-sent from here. Same safety rules as the other stores: a file
that is not this store is refused, every storage problem raises ``DataValidationError``.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType

from aate.domain.errors import DataValidationError
from aate.execution.orders import ManagedOrder
from aate.execution.positions import Position

APPLICATION_ID = 0x41415445  # "AATE"
SCHEMA_VERSION = 1002  # differs from candle (M1) and re-entry (M2c) stores

_SCHEMA = (
    "CREATE TABLE orders (client_order_id TEXT PRIMARY KEY, body TEXT NOT NULL)",
    "CREATE TABLE positions (position_id TEXT PRIMARY KEY, body TEXT NOT NULL)",
)
_TABLES = {"orders", "positions"}


class SqliteExecutionStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self._path, isolation_level=None)
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot open execution state: {exc}") from exc
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteExecutionStore":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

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

    def _init_schema(self) -> None:
        try:
            app_id = self._conn.execute("PRAGMA application_id").fetchone()[0]
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                r[0]
                for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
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
                    "file is not a supported execution state database; refusing to use it"
                )
            self._conn.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error as exc:
            raise DataValidationError(f"execution state is unusable: {exc}") from exc

    def _put(self, table: str, key_column: str, key: str, body: str) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    f"INSERT INTO {table} ({key_column}, body) VALUES (?, ?) "  # noqa: S608
                    f"ON CONFLICT({key_column}) DO UPDATE SET body = excluded.body",
                    (key, body),
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"execution state write failed: {exc}") from exc

    def _all(self, table: str) -> list[str]:
        try:
            with self._transaction():
                rows = self._conn.execute(f"SELECT body FROM {table} ORDER BY rowid")  # noqa: S608
                return [r[0] for r in rows]
        except sqlite3.Error as exc:
            raise DataValidationError(f"execution state read failed: {exc}") from exc

    def save_order(self, order: ManagedOrder) -> None:
        self._put("orders", "client_order_id", order.client_order_id, order.model_dump_json())

    def save_position(self, position: Position) -> None:
        self._put("positions", "position_id", position.position_id, position.model_dump_json())

    def load_orders(self) -> tuple[ManagedOrder, ...]:
        try:
            return tuple(ManagedOrder.model_validate_json(b) for b in self._all("orders"))
        except ValueError as exc:
            raise DataValidationError("a stored order is unreadable") from exc

    def load_positions(self) -> tuple[Position, ...]:
        try:
            return tuple(Position.model_validate_json(b) for b in self._all("positions"))
        except ValueError as exc:
            raise DataValidationError("a stored position is unreadable") from exc
