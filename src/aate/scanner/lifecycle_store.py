"""SQLite persistence of the watchlist lifecycle state (M9e, ADR-032).

Members, cooldowns and handled stop-outs survive a restart. ``save`` replaces the whole state in
ONE transaction (a crash leaves the old or the new state, never a mix). The schema version is in
``PRAGMA user_version``; an unknown database aborts (same convention as the other stores).
"""

import sqlite3
from pathlib import Path
from types import TracebackType

from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.scanner.lifecycle import Cooldown, LifecycleState, MemberState

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE members (
    pair TEXT PRIMARY KEY, admitted_at TEXT NOT NULL, scans_in INTEGER NOT NULL,
    entry_volume TEXT NOT NULL, entry_spread TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE cooldowns (
    pair TEXT PRIMARY KEY, until TEXT NOT NULL, reason TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE stop_outs_seen (position_id TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


class SqliteLifecycleStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self._path)
            self._init_schema()
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot open watchlist state: {exc}") from exc

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteLifecycleStore":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _init_schema(self) -> None:
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        tables = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if version == 0 and not tables:
            with self._conn:
                self._conn.executescript(_SCHEMA)
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise DataValidationError(
                f"watchlist state has schema version {version} (expected {SCHEMA_VERSION}) "
                "or is not a watchlist state; refusing to modify it"
            )

    def load(self) -> LifecycleState:
        try:
            members = tuple(
                MemberState(
                    pair=Pair.parse(r[0]),
                    admitted_at=r[1],
                    scans_in=r[2],
                    entry_volume_quote_24h=r[3],
                    entry_spread_bps=r[4],
                )
                for r in self._conn.execute(
                    "SELECT pair, admitted_at, scans_in, entry_volume, entry_spread"
                    " FROM members ORDER BY pair"
                )
            )
            cooldowns = tuple(
                Cooldown(pair=Pair.parse(r[0]), until=r[1], reason=r[2])
                for r in self._conn.execute("SELECT pair, until, reason FROM cooldowns")
            )
            seen = tuple(
                r[0]
                for r in self._conn.execute(
                    "SELECT position_id FROM stop_outs_seen ORDER BY position_id"
                )
            )
            row = self._conn.execute("SELECT value FROM meta WHERE key='last_scan_at'").fetchone()
        except (sqlite3.Error, ValueError) as exc:
            raise DataValidationError(f"cannot read watchlist state: {exc}") from exc
        return LifecycleState(
            members=members,
            cooldowns=cooldowns,
            stop_outs_seen=seen,
            last_scan_at=None if row is None else row[0],
        )

    def save(self, state: LifecycleState) -> None:
        try:
            with self._conn:
                for table in ("members", "cooldowns", "stop_outs_seen", "meta"):
                    self._conn.execute(f"DELETE FROM {table}")  # noqa: S608 (fixed names)
                self._conn.executemany(
                    "INSERT INTO members VALUES (?,?,?,?,?)",
                    [
                        (
                            m.pair.id,
                            m.admitted_at.isoformat(),
                            m.scans_in,
                            str(m.entry_volume_quote_24h),
                            str(m.entry_spread_bps),
                        )
                        for m in state.members
                    ],
                )
                self._conn.executemany(
                    "INSERT INTO cooldowns VALUES (?,?,?)",
                    [(c.pair.id, c.until.isoformat(), c.reason) for c in state.cooldowns],
                )
                self._conn.executemany(
                    "INSERT INTO stop_outs_seen VALUES (?)", [(i,) for i in state.stop_outs_seen]
                )
                if state.last_scan_at is not None:
                    self._conn.execute(
                        "INSERT INTO meta VALUES ('last_scan_at', ?)",
                        (state.last_scan_at.isoformat(),),
                    )
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot save watchlist state: {exc}") from exc
