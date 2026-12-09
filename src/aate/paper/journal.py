"""Persistent decision journal (M7f): one JSON row per tick, append-only SQLite."""

import sqlite3
from pathlib import Path

from aate.orchestration import TickRecord


class SqliteJournal:
    def __init__(self, path: str | Path) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), isolation_level=None)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS ticks (now_us INTEGER PRIMARY KEY, body TEXT NOT NULL)"
        )

    def record(self, record: TickRecord) -> None:
        us = int(record.now.timestamp() * 1_000_000)
        # OR REPLACE: a tick re-run after a crash overwrites its own row instead of duplicating.
        self._conn.execute(
            "INSERT OR REPLACE INTO ticks (now_us, body) VALUES (?, ?)",
            (us, record.model_dump_json()),
        )

    def records(self) -> list[TickRecord]:
        rows = self._conn.execute("SELECT body FROM ticks ORDER BY now_us").fetchall()
        return [TickRecord.model_validate_json(r[0]) for r in rows]

    def close(self) -> None:
        self._conn.close()


__all__ = ["SqliteJournal"]
