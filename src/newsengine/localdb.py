"""Small local SQLite helper (ARCH 14.3) [O-08, O-25].

One file (or ``:memory:``) holding the things that must survive a restart even with Mongo
unreachable:

- ``quota``      per provider per UTC day call counters (:class:`QuotaCounter`)
- ``bus_events`` the event log behind the SSE stream (used from P7)
- ``outbox``     writes waiting to drain to Mongo (P9b); ``outbox_dead`` rows Mongo refused
- ``kv``         small key/value state

File databases run with ``journal_mode=WAL`` so readers never block the writer. Calls are tiny,
so there is a sync API (used by the quota counter) and an async API that runs the same calls in
a worker thread (``asyncio.to_thread``) for anything that might be slower.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS quota (
        provider TEXT NOT NULL,
        day      TEXT NOT NULL,
        used     INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (provider, day)
    )""",
    """CREATE TABLE IF NOT EXISTS bus_events (
        seq     INTEGER PRIMARY KEY,
        type    TEXT NOT NULL,
        ts      TEXT NOT NULL,
        payload TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS outbox (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        collection TEXT NOT NULL,
        op         TEXT NOT NULL,
        doc        TEXT NOT NULL,
        created    TEXT NOT NULL
    )""",
    # outbox rows Mongo refused for a reason other than an outage (P9b): kept for a person
    """CREATE TABLE IF NOT EXISTS outbox_dead (
        id         INTEGER PRIMARY KEY,
        collection TEXT NOT NULL,
        op         TEXT NOT NULL,
        doc        TEXT NOT NULL,
        created    TEXT NOT NULL,
        error      TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS kv (
        k TEXT PRIMARY KEY,
        v TEXT NOT NULL
    )""",
)

Params = Sequence[Any]


class LocalDB:
    """SQLite with WAL, the engine tables, and a lock so threads never interleave."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.journal_mode = str(self._conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        self._conn.execute("PRAGMA synchronous=NORMAL")
        for stmt in SCHEMA:
            self._conn.execute(stmt)

    # ------------------------------------------------------------ sync API
    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Commit related synchronous writes together. Never await inside the block."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

    def execute_sync(self, sql: str, params: Params = ()) -> int:
        """Run one statement; returns the number of changed rows."""
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return cur.rowcount

    def fetch_sync(self, sql: str, params: Params = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    # ------------------------------------------------------------ async API
    async def execute(self, sql: str, params: Params = ()) -> int:
        return await asyncio.to_thread(self.execute_sync, sql, params)

    async def fetch(self, sql: str, params: Params = ()) -> list[tuple[Any, ...]]:
        return await asyncio.to_thread(self.fetch_sync, sql, params)

    # ------------------------------------------------------------ kv helpers
    def kv_get(self, key: str) -> str | None:
        rows = self.fetch_sync("SELECT v FROM kv WHERE k = ?", (key,))
        return str(rows[0][0]) if rows else None

    def kv_set(self, key: str, value: str) -> None:
        self.execute_sync(
            "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (key, value),
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
