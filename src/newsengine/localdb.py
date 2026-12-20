"""Small local SQLite helper (ARCH 14.3) [O-08, O-25].

The primary file (or ``:memory:``) holds state that must survive a restart even with Mongo
unreachable. DurableStore uses a separate recovery file for offline copies and rejected URLs.
Both files use the same schema:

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
from collections.abc import Sequence
from functools import cached_property
from pathlib import Path
from typing import Any

from newsengine.logging import get_logger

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
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.journal_mode = str(self._conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        self._conn.execute("PRAGMA synchronous=NORMAL")
        for stmt in SCHEMA:
            self._conn.execute(stmt)

    # ------------------------------------------------------------ sync API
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

    async def read_cache(self, sql: str, params: Params = ()) -> list[tuple[Any, ...]]:
        """Keep idle reads local. Retry a transient recovery read once on a worker."""
        try:
            if not self._lock.acquire(blocking=False):
                return await self.fetch(sql, params)
            try:
                return self._conn.execute(sql, tuple(params)).fetchall()
            finally:
                self._lock.release()
        except sqlite3.Error as exc:
            get_logger(__name__).warning("store.recovery_read_retry", error=type(exc).__name__)
            return await self.fetch(sql, params)

    # ------------------------------------------------------------ kv helpers
    def kv_get(self, key: str) -> str | None:
        rows = self.fetch_sync("SELECT v FROM kv WHERE k = ?", (key,))
        return str(rows[0][0]) if rows else None

    def kv_set(self, key: str, value: str) -> None:
        self.execute_sync(
            "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (key, value),
        )

    @cached_property
    def recovery(self) -> LocalDB:
        """Independent writer for optional recovery data. WAL still serializes
        writers to one file, even on separate connections and worker threads.
        """
        if self.path != ":memory:":
            try:
                return LocalDB(self.path + ".recovery")
            except (OSError, sqlite3.Error) as exc:
                get_logger(__name__).warning("store.recovery_unavailable", error=type(exc).__name__)
        return LocalDB()

    def close(self) -> None:
        if "recovery" in self.__dict__:
            self.recovery.close()
        with self._lock:
            self._conn.close()
