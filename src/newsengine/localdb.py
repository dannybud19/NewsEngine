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
a worker thread. Recovery gets a separate queue, including open and close.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from functools import cached_property, partial
from pathlib import Path
from queue import SimpleQueue
from typing import Any
from weakref import finalize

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

# Primary file only: the recovery file keeps the schema above and nothing else.
# Keep recent gate evidence after successful drain, even between snapshots. ``queued``
# is 1 once Mongo has the alert or an outbox row carries it: only then may it be trimmed.
RECENT_ALERTS = """CREATE TABLE IF NOT EXISTS recent_alerts (
        id      TEXT PRIMARY KEY,
        created TEXT NOT NULL,
        doc     TEXT NOT NULL,
        queued  INTEGER NOT NULL DEFAULT 0
    )"""

Params = Sequence[Any]


def unusable(exc: Exception, path: Path) -> bool:
    """True when ``exc`` means that the file at ``path`` itself is damaged or cannot be
    opened. A lock, a full disk or a read-only disk is not that: the file may be fine."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return False
    primary = code & 0xFF  # SQLite keeps the detail in the higher bits
    if primary == sqlite3.SQLITE_CANTOPEN:
        return path.exists()
    return primary in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def set_aside(path: Path) -> Path:
    """Rename a damaged SQLite file to the first free ``<name>.damaged-N`` and return that.
    The write-ahead log goes first: SQLite would replay a leftover one into the new file."""
    n = 1
    while (kept := path.with_name(f"{path.name}.damaged-{n}")).exists():
        n += 1
    for suffix in ("-wal", "-shm", ""):
        part = Path(f"{path}{suffix}")
        if part.exists():
            part.rename(f"{kept}{suffix}")
    return kept


class _RecoveryWorker:
    """Serialize optional SQLite operations without holding up process exit.

    Python joins executor pools on exit even with shutdown(wait=False). This
    daemon owns only the disposable sibling file. The primary connection uses
    the normal executor and its normal shutdown guarantees.
    """

    def __init__(self) -> None:
        self._jobs: SimpleQueue[Callable[[], None] | None] = SimpleQueue()
        self._stop = finalize(self, self._jobs.put, None)
        threading.Thread(
            target=self._consume, args=(self._jobs,), name="recovery", daemon=True
        ).start()

    @staticmethod
    def _consume(jobs: SimpleQueue[Callable[[], None] | None]) -> None:
        while (job := jobs.get()) is not None:
            job()
            del job

    async def call[T](self, operation: Callable[[], T]) -> T:
        result: Future[T] = Future()

        def run() -> None:
            if not result.set_running_or_notify_cancel():
                return
            try:
                result.set_result(operation())
            except BaseException as exc:
                result.set_exception(exc)

        if not self._stop.alive:
            # A copy may have finished its read just as shutdown closed the queue.
            raise asyncio.CancelledError("recovery closed")
        self._jobs.put(run)
        return await asyncio.wrap_future(result)

    def close(self, close_db: Callable[[], None]) -> None:
        if self._stop.alive:
            self._jobs.put(close_db)
            self._stop()


class LocalDB:
    """SQLite with WAL, the engine tables, and a lock so threads never interleave."""

    def __init__(self, path: str | Path = ":memory:", *, recovery: bool = False) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._worker: _RecoveryWorker | None = None
        try:
            self._open(recovery=recovery)
        except sqlite3.Error as exc:
            # The recovery file has its own fallback. This one is opened at every start, so a
            # damaged file would keep the engine from ever starting again [D-02].
            if recovery or not unusable(exc, Path(self.path)):
                raise
            kept = set_aside(Path(self.path))
            get_logger(__name__).warning(
                "localdb.file_set_aside",
                file=Path(self.path).name,
                kept_as=kept.name,
                error=str(exc)[:200],
                effect="starting with a new file: call counts and the Claude cost of today and "
                "of this month start at 0, so the monthly cap starts again (the daily cap still "
                "applies). Writes still waiting for Mongo stay in the kept file",
            )
            self._open(recovery=recovery)

    def _open(self, *, recovery: bool) -> None:
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        try:
            self.journal_mode = str(self._conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
            self._conn.execute("PRAGMA synchronous=NORMAL")
            for stmt in SCHEMA:
                self._conn.execute(stmt)
            if not recovery:
                self._primary_schema()
                self._check_pages()
        except Exception:
            self._conn.close()
            raise

    def _check_pages(self) -> None:
        """Damage deep in the file shows only when that page is read, which may be hours in."""
        found = str(self._conn.execute("PRAGMA quick_check(1)").fetchone()[0])
        if found != "ok":
            exc = sqlite3.DatabaseError(found)
            exc.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
            raise exc

    def _primary_schema(self) -> None:
        """The local alert cache, in the primary file only."""
        self._conn.execute(RECENT_ALERTS)
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(recent_alerts)")}
        if "queued" not in columns:  # a file from before the column: nothing is vouched for
            self._conn.execute(
                "ALTER TABLE recent_alerts ADD COLUMN queued INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS recent_alerts_created ON recent_alerts (created)"
        )
        # Only rows not yet handed to Mongo: the check for one, and each page of the
        # hand-over, stay quick whatever the number of rows already handed over.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS recent_alerts_unqueued"
            " ON recent_alerts (created, id) WHERE queued = 0"
        )

    # ------------------------------------------------------------ sync API
    def execute_sync(self, sql: str, params: Params = ()) -> int:
        """Run one statement; returns the number of changed rows."""
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return cur.rowcount

    def execute_cache(self, sql: str, params: Params = ()) -> int:
        """A write to the local alert cache: the same as ``execute_sync``, kept apart from
        the outbox and event-log writes of the publication path."""
        with self._lock:
            return self._conn.execute(sql, tuple(params)).rowcount

    def fetch_sync(self, sql: str, params: Params = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    # ------------------------------------------------------------ async API
    async def execute(self, sql: str, params: Params = ()) -> int:
        if self._worker is not None:
            return await self._worker.call(partial(self.execute_sync, sql, params))
        return await asyncio.to_thread(self.execute_sync, sql, params)

    async def fetch(self, sql: str, params: Params = ()) -> list[tuple[Any, ...]]:
        if self._worker is not None:
            return await self._worker.call(partial(self.fetch_sync, sql, params))
        return await asyncio.to_thread(self.fetch_sync, sql, params)

    async def read_cache(self, sql: str, params: Params = ()) -> list[tuple[Any, ...]]:
        """Even an uncontended SELECT can block on disk or a SQLite lock."""
        try:
            return await self.fetch(sql, params)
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
    def _recovery_worker(self) -> _RecoveryWorker:
        return _RecoveryWorker()

    async def open_recovery(self) -> None:
        await self._recovery_worker.call(lambda: self.recovery)

    @cached_property
    def recovery(self) -> LocalDB:
        """Independent connection and file. Even WAL serializes writers to one file."""
        try:
            db = LocalDB(
                self.path if self.path == ":memory:" else self.path + ".recovery", recovery=True
            )
        except (OSError, sqlite3.Error) as exc:
            get_logger(__name__).warning("store.recovery_unavailable", error=type(exc).__name__)
            db = LocalDB(recovery=True)
        db._worker = self._recovery_worker
        return db

    async def save_cache(self, key: str, value: str) -> None:
        assert self._worker is not None
        await self._worker.call(partial(self.kv_set, key, value))

    def _close_recovery(self) -> None:
        if "recovery" in self.__dict__:
            try:
                self.recovery.close()
            except sqlite3.Error as exc:
                get_logger(__name__).warning(
                    "store.recovery_close_failed", error=type(exc).__name__
                )

    def close(self) -> None:
        if "_recovery_worker" in self.__dict__:
            self._recovery_worker.close(self._close_recovery)
        with self._lock:
            self._conn.close()
