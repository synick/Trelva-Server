"""
Sample history in SQLite, for the barograph and trend graphs.

Every tick adds the current readings to a running sum; every INTERVAL the
averages are written as one row per metric. Old rows are pruned hourly.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

SKIP = {"pico.online"}


class History:
    def __init__(self, path: Path, interval_s: float = 60.0, keep_days: float = 30.0) -> None:
        self.path = path
        self.interval_s = interval_s
        self.keep_days = keep_days
        self._sums: dict[str, list[float]] = {}
        self._window_start = time.time()
        self._last_prune = 0.0
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS samples (ts INTEGER NOT NULL, "
                       "key TEXT NOT NULL, value REAL NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS samples_key_ts ON samples(key, ts)")

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def add(self, metrics: dict[str, dict]) -> None:
        for key, m in metrics.items():
            if key in SKIP or key.endswith(".online"):
                continue
            acc = self._sums.setdefault(key, [0.0, 0])
            acc[0] += m["value"]
            acc[1] += 1

    async def maybe_flush(self) -> None:
        now = time.time()
        if now - self._window_start < self.interval_s:
            return
        rows = [(int(now), k, s / n) for k, (s, n) in self._sums.items() if n]
        self._sums.clear()
        self._window_start = now
        prune = now - self._last_prune > 3600
        if prune:
            self._last_prune = now
        if rows or prune:
            await asyncio.to_thread(self._write, rows, now - self.keep_days * 86400 if prune else None)

    def _write(self, rows: list[tuple], prune_before: float | None) -> None:
        with self._db() as db:
            db.executemany("INSERT INTO samples VALUES (?, ?, ?)", rows)
            if prune_before is not None:
                db.execute("DELETE FROM samples WHERE ts < ?", (int(prune_before),))

    async def add_rows(self, rows: list[tuple[int, str, float]]) -> None:
        """Store (ts, key, value) rows as they are: readings that carry their
        own time, e.g. a sensor board's backfill."""
        if rows:
            await asyncio.to_thread(self._write, rows, None)

    async def query(self, key: str, hours: float, points: int = 300) -> list[list[float]]:
        return await asyncio.to_thread(self._query, key, hours, points)

    def _query(self, key: str, hours: float, points: int) -> list[list[float]]:
        since = int(time.time() - hours * 3600)
        bucket = max(int(hours * 3600 / max(points, 1)), int(self.interval_s))
        with self._db() as db:
            cur = db.execute(
                "SELECT (ts / ?) * ? AS b, AVG(value) FROM samples "
                "WHERE key = ? AND ts >= ? GROUP BY b ORDER BY b",
                (bucket, bucket, key, since))
            return [[row[0], round(row[1], 3)] for row in cur]

    async def keys(self) -> list[str]:
        def _keys() -> list[str]:
            with self._db() as db:
                return [r[0] for r in db.execute("SELECT DISTINCT key FROM samples")]
        return await asyncio.to_thread(_keys)
