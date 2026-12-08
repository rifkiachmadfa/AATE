"""Persistent re-entry state in its own SQLite file (M2c).

Fail-closed rules:
- A new file is UNINITIALIZED: ``load_state`` returns None and entries are blocked. A deleted or
  replaced file therefore never looks like "no exits ever". ``initialize`` is an explicit,
  one-time act (intended after a CLEAN reconciliation), and nothing before it is trusted.
- Events are append-only; the state is the newest of each kind, so a late or duplicate report can
  never shorten a lock.
- A setup is consumed at most once per pullback, atomically, and refused if it expired or if an
  exit or abnormal event overtook it.
- A file that is not a strategy state file (including the candle history) is refused untouched.
- Every storage problem raises ``DataValidationError``; callers treat that as unknown state.

Writers: the Position Manager (M3) records exits; the entry evaluator records abnormal
conditions; the Execution Manager (M3) consumes a setup BEFORE submitting an order for it.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Protocol

from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.types import require_utc
from aate.strategy.models import ExitKind, ReentryState, Setup, SetupNotUsableError

APPLICATION_ID = 0x41415445  # "AATE"
# Distinct from the candle store's version numbers so neither store accepts the other's file.
SCHEMA_VERSION = 1001

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_US = timedelta(microseconds=1)
_ABNORMAL = "abnormal"

_SCHEMA = (
    "CREATE TABLE tracking (id INTEGER PRIMARY KEY CHECK (id = 1), since_us INTEGER NOT NULL)",
    "CREATE TABLE events (id INTEGER PRIMARY KEY, pair TEXT NOT NULL, kind TEXT NOT NULL, "
    "at_us INTEGER NOT NULL)",
    "CREATE INDEX events_pair ON events (pair, kind, at_us)",
    "CREATE TABLE consumed (pullback_id TEXT PRIMARY KEY, setup_id TEXT NOT NULL, "
    "pair TEXT NOT NULL, consumed_at_us INTEGER NOT NULL)",
)
_TABLES = {"tracking", "events", "consumed"}


class ReentryStateStore(Protocol):
    def load_state(self, pair: Pair) -> ReentryState | None:
        """Known state of ``pair``; None if the store was never initialized."""
        ...

    def record_exit(self, pair: Pair, exited_at: datetime, kind: ExitKind) -> None: ...

    def record_abnormal(self, pair: Pair, at: datetime) -> None: ...

    def consume_setup(self, setup: Setup, at: datetime) -> None: ...


def _us(value: datetime) -> int:
    return (require_utc(value) - _EPOCH) // _ONE_US


def _time(value: object) -> datetime:
    if not isinstance(value, int):
        raise DataValidationError("strategy state holds a corrupt timestamp")
    try:
        return _EPOCH + value * _ONE_US
    except OverflowError as exc:
        raise DataValidationError("strategy state holds a corrupt timestamp") from exc


class SqliteReentryStateStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        try:
            # Autocommit mode: transactions are opened explicitly in ``_transaction``.
            self._conn = sqlite3.connect(self._path, isolation_level=None)
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot open strategy state: {exc}") from exc
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteReentryStateStore":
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
                    "file is not a supported strategy state database; refusing to use it"
                )
            self._conn.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error as exc:
            raise DataValidationError(f"strategy state is unusable: {exc}") from exc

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

    def initialize(self, at: datetime) -> None:
        """Start tracking at ``at``. Refuses to run twice (the origin is never moved)."""
        since = _us(at)
        try:
            with self._transaction():
                if self._tracking_since() is not None:
                    raise DataValidationError("strategy state is already initialized")
                self._conn.execute("INSERT INTO tracking (id, since_us) VALUES (1, ?)", (since,))
        except sqlite3.Error as exc:
            raise DataValidationError(f"strategy state write failed: {exc}") from exc

    def load_state(self, pair: Pair) -> ReentryState | None:
        try:
            with self._transaction():
                return self._read(pair)
        except sqlite3.Error as exc:
            raise DataValidationError(f"strategy state read failed: {exc}") from exc

    def record_exit(self, pair: Pair, exited_at: datetime, kind: ExitKind) -> None:
        """Record any sell that closed or reduced a position."""
        self._record(pair, ExitKind(kind).value, exited_at)

    def record_abnormal(self, pair: Pair, at: datetime) -> None:
        self._record(pair, _ABNORMAL, at)

    def consume_setup(self, setup: Setup, at: datetime) -> None:
        """Mark the setup's pullback as used. Raises ``SetupNotUsableError`` if not allowed."""
        now = require_utc(at)
        try:
            with self._transaction():
                state = self._read(setup.pair)
                if state is None:
                    raise SetupNotUsableError("re-entry state is not initialized")
                if not setup.created_at <= now < setup.expires_at:
                    raise SetupNotUsableError("setup is not within its lifetime")
                if setup.pullback_id in state.consumed_pullback_ids:
                    raise SetupNotUsableError("pullback was already used")
                if setup.pullback_started_at < state.tracking_since or (
                    state.last_exit_at is not None
                    and setup.pullback_started_at < state.last_exit_at
                ):
                    raise SetupNotUsableError("pullback predates tracking or the last exit")
                if (
                    state.last_abnormal_at is not None
                    and state.last_abnormal_at >= setup.created_at
                ):
                    raise SetupNotUsableError("abnormal condition after the setup was created")
                self._conn.execute(
                    "INSERT INTO consumed VALUES (?,?,?,?)",
                    (setup.pullback_id, setup.setup_id, setup.pair.id, _us(now)),
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"strategy state write failed: {exc}") from exc

    # ------------------------------------------------------------ internals

    def _record(self, pair: Pair, kind: str, at: datetime) -> None:
        moment = _us(at)
        try:
            with self._transaction():
                self._conn.execute(
                    "INSERT INTO events (pair, kind, at_us) VALUES (?,?,?)",
                    (pair.id, kind, moment),
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"strategy state write failed: {exc}") from exc

    def _tracking_since(self) -> datetime | None:
        row = self._conn.execute("SELECT since_us FROM tracking WHERE id = 1").fetchone()
        return None if row is None else _time(row[0])

    def _read(self, pair: Pair) -> ReentryState | None:
        since = self._tracking_since()
        if since is None:
            return None
        newest: dict[str, datetime] = {}
        known = {kind.value for kind in ExitKind} | {_ABNORMAL}
        for kind, value in self._conn.execute(
            "SELECT kind, MAX(at_us) FROM events WHERE pair=? GROUP BY kind", (pair.id,)
        ):
            if kind not in known:
                raise DataValidationError(f"strategy state holds an unknown event kind {kind!r}")
            newest[kind] = _time(value)
        exits = [newest[k.value] for k in ExitKind if k.value in newest]
        consumed = frozenset(
            row[0]
            for row in self._conn.execute(
                "SELECT pullback_id FROM consumed WHERE pair=?", (pair.id,)
            )
        )
        return ReentryState(
            pair=pair,
            tracking_since=since,
            last_exit_at=max(exits, default=None),
            last_stop_out_at=newest.get(ExitKind.STOP_OUT.value),
            last_abnormal_at=newest.get(_ABNORMAL),
            consumed_pullback_ids=consumed,
        )


__all__ = ["ReentryStateStore", "SqliteReentryStateStore"]
