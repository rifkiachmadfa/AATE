"""SQLite recorder of scan snapshots (M9d, ADR-031).

There is no historical ticker data, so every scan is persisted (watchlist, all scores with
components, rejections) to allow out-of-sample validation later (M9g). Each scan keeps the full
``Watchlist`` as JSON plus one flat row per score for querying. Append-only; recording failures
never affect the scan result (see ``ScannerService``). All SQL is parameterized; the schema
version lives in ``PRAGMA user_version`` and an unknown database aborts.
"""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

from aate.domain.errors import DataValidationError
from aate.scanner.models import Watchlist

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE scans (
    scan_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     INTEGER NOT NULL,
    complete       INTEGER NOT NULL,
    error          TEXT,
    config_hash    TEXT    NOT NULL,
    est_requests   INTEGER NOT NULL,
    watchlist_json TEXT    NOT NULL
);
CREATE INDEX scans_created ON scans (created_at);
CREATE TABLE scan_scores (
    scan_id    INTEGER NOT NULL REFERENCES scans (scan_id),
    pair       TEXT    NOT NULL,
    stage      TEXT    NOT NULL,
    rank       INTEGER,
    total      TEXT    NOT NULL,
    last       TEXT    NOT NULL,
    spread_bps TEXT    NOT NULL,
    volume_24h TEXT    NOT NULL,
    ret_24h    TEXT    NOT NULL,
    blocked    INTEGER NOT NULL,
    PRIMARY KEY (scan_id, pair, stage)
) WITHOUT ROWID;
CREATE INDEX scan_scores_pair ON scan_scores (pair, scan_id);
"""


class SqliteScanStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self._path)
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot open scan store: {exc}") from exc
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SqliteScanStore":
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
                    f"scan store has schema version {version} (expected {SCHEMA_VERSION}) "
                    "or is not a scan store; refusing to modify it"
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot initialise scan store: {exc}") from exc

    # ------------------------------------------------------------ write

    def record(self, watchlist: Watchlist) -> int:
        """Persist one scan atomically. Returns its ``scan_id``."""
        ranks = {e.pair: e.rank for e in watchlist.entries}
        try:
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO scans (created_at, complete, error, config_hash, est_requests,"
                    " watchlist_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        int(watchlist.created_at.timestamp()),
                        int(watchlist.complete),
                        watchlist.error,
                        watchlist.config_hash,
                        watchlist.estimated_requests,
                        watchlist.model_dump_json(),
                    ),
                )
                scan_id = int(cur.lastrowid or 0)
                self._conn.executemany(
                    "INSERT OR REPLACE INTO scan_scores (scan_id, pair, stage, rank, total, last,"
                    " spread_bps, volume_24h, ret_24h, blocked) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            scan_id,
                            s.pair.id,
                            s.stage,
                            ranks.get(s.pair) if s.stage == "full" else None,
                            str(s.total),
                            str(s.last),
                            str(s.spread_bps),
                            str(s.volume_quote_24h),
                            str(s.ret_24h_pct),
                            int(s.blocked),
                        )
                        for s in watchlist.scores
                    ],
                )
        except sqlite3.Error as exc:
            raise DataValidationError(f"cannot record scan: {exc}") from exc
        return scan_id

    # ------------------------------------------------------------ read

    def load_watchlist(self, scan_id: int) -> Watchlist:
        row = self._conn.execute(
            "SELECT watchlist_json FROM scans WHERE scan_id = ?", (scan_id,)
        ).fetchone()
        if row is None:
            raise DataValidationError(f"no scan with id {scan_id}")
        return Watchlist.model_validate_json(row[0])

    def latest_watchlist(self) -> Watchlist | None:
        row = self._conn.execute(
            "SELECT watchlist_json FROM scans ORDER BY scan_id DESC LIMIT 1"
        ).fetchone()
        return None if row is None else Watchlist.model_validate_json(row[0])

    def scan_ids(self, *, start: datetime, end: datetime) -> list[int]:
        """Scan ids with ``start <= created_at <= end`` in chronological order."""
        rows = self._conn.execute(
            "SELECT scan_id FROM scans WHERE created_at BETWEEN ? AND ? ORDER BY scan_id",
            (int(start.astimezone(UTC).timestamp()), int(end.astimezone(UTC).timestamp())),
        ).fetchall()
        return [int(r[0]) for r in rows]

    def count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0])
