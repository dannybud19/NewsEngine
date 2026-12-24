"""LocalStore: the in-memory store plus a copy of its rows in one SQLite file, so a restart
without Mongo keeps stories, articles, alerts, digests, ticks and bars [O-88, D-02, O-12].

Memory answers every read and holds every rule (``InMemoryStore``); the file is only read at
start. A write marks its row and returns. A background task writes the marked rows in a
worker thread, all of them in one transaction, so:

- the event loop never waits for the disk;
- a problem with this file alone never reaches price polling, news polling or an alert. The
  rows stay marked and the next write tries again. ``/health`` and one log line say so. (A
  full disk also stops ``local.sqlite3``, and with it polling and alerts can stop);
- after a ``kill -9`` the file holds everything up to some moment, never half a batch.

An interrupt is written only once it has its event-log number (``Alert.seq``). Delivery is
decided by the event log, as without this file. A row saved before that would, after a
crash in between, block the alert that was never sent.

A damaged file is renamed and kept, the rows read so far go into a new one, and the engine
starts. A single bad row is skipped.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel

from newsengine.localdb import set_aside, unusable
from newsengine.logging import get_logger
from newsengine.models import (
    Alert,
    Article,
    Digest,
    IngestState,
    LatestPrice,
    PriceBar,
    PriceTick,
    Story,
    Tier,
)
from newsengine.store.memory import InMemoryStore

log = get_logger(__name__)

ROWS_FILE: Final = "rows.sqlite3"  # beside local.sqlite3, which keeps its own quick lock
RETRY_ROWS: Final = 200  # after a failure, test the disk with this many rows first
LOCK_WAIT_S = 5.0
TABLE: Final = (
    "CREATE TABLE IF NOT EXISTS docs (kind TEXT NOT NULL, id TEXT NOT NULL, doc TEXT NOT NULL,"
    " PRIMARY KEY (kind, id))"
)
MODELS: Final[dict[str, type[BaseModel]]] = {
    "articles": Article,
    "stories": Story,
    "alerts": Alert,
    "digests": Digest,
    "ingest": IngestState,
    "latest": LatestPrice,
    "bars": PriceBar,
    "ticks": PriceTick,
}
RETIRED: Final = "retired_keys"  # id = dedupe key, doc = alert id (plain text)

Row = BaseModel | str
Key = tuple[str, str]  # (kind, id)


@dataclass
class Loaded:
    rows: list[tuple[str, str, Any]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    set_aside: bool = False
    error: Exception | None = None


class RowsFile:
    """The SQLite file. Blocking: every call here runs in a worker thread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _open(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path, timeout=LOCK_WAIT_S, check_same_thread=False, isolation_level=None
            )
            try:
                conn.text_factory = bytes  # a row that is not UTF-8 is one bad row, no more
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(TABLE)
            except BaseException:
                conn.close()
                raise
            self._conn = conn
        return self._conn

    def _close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            conn.close()

    def close(self) -> None:
        with self._lock:
            self._close()

    def load(self) -> Loaded:
        """Every readable row. Never raises: the engine starts with what there is."""
        out = Loaded()
        with self._lock:
            try:
                self._read(out)
            except (OSError, sqlite3.Error) as exc:
                self._drop_connection()
                out.error = exc
                if unusable(exc, self.path):
                    self._start_again(out, exc)
        return out

    def _read(self, out: Loaded) -> None:
        for kind_b, id_b, doc in self._open().execute("SELECT kind, id, doc FROM docs"):
            kind, row_id = _text(kind_b), _text(id_b)
            try:
                if kind == RETIRED:
                    row: Row = bytes(doc).decode()
                else:
                    row = MODELS[kind].model_validate_json(doc)
            except (KeyError, TypeError, ValueError):
                out.skipped.append(f"{kind}:{row_id}")
                continue
            out.rows.append((kind, row_id, row))

    def _start_again(self, out: Loaded, exc: Exception) -> None:
        try:
            kept = set_aside(self.path)
            log.warning(
                "store.file_set_aside",
                file=self.path.name,
                kept_as=kept.name,
                rows_recovered=len(out.rows),
                error=str(exc)[:200],
                action="Nothing to do. Delete the kept file when you no longer want it.",
            )
            self._open()
        except (OSError, sqlite3.Error) as again:
            self._drop_connection()
            out.error = again
            return
        out.set_aside, out.error = True, None

    def _drop_connection(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            self._close()

    def write(self, docs: Sequence[tuple[str, str, str | None]]) -> None:
        """Upsert each ``(kind, id, doc)``, or delete it when ``doc`` is None: all or nothing."""
        with self._lock:
            conn = self._open()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(
                    "INSERT INTO docs (kind, id, doc) VALUES (?, ?, ?)"
                    " ON CONFLICT (kind, id) DO UPDATE SET doc = excluded.doc",
                    [d for d in docs if d[2] is not None],
                )
                conn.executemany(
                    "DELETE FROM docs WHERE kind = ? AND id = ?",
                    [d[:2] for d in docs if d[2] is None],
                )
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):  # SQLite may have rolled back already
                    conn.execute("ROLLBACK")
                raise


class LocalStore(InMemoryStore):
    def __init__(self, path: str | Path) -> None:
        super().__init__()
        self.file = RowsFile(Path(path))
        self.last_error: str | None = None
        self._loaded = False
        self._dirty: dict[Key, Row | None] = {}  # rows to write; None = delete
        self._writer: asyncio.Task[None] | None = None

    # ------------------------------------------------------------ lifecycle
    async def init(self) -> None:
        await super().init()
        if self._loaded:
            return
        found = await asyncio.to_thread(self.file.load)
        self._loaded = True
        await self._take(found.rows)
        if found.skipped:
            log.warning(
                "store.rows_skipped", count=len(found.skipped), first=sorted(found.skipped)[:5]
            )
        if found.error is not None:
            self._failed(found.error)
        if found.set_aside:
            for kind, row_id, row in found.rows:
                self._save(kind, row_id, row)
        log.info("store.local_file", file=self.file.path.name, rows=len(found.rows))

    async def _take(self, rows: Sequence[tuple[str, str, Any]]) -> None:
        """Put loaded rows in memory. They are ours alone, so nothing is copied."""
        ticks: list[PriceTick] = []
        plain: dict[str, dict[str, Any]] = {
            "stories": self._stories,
            "digests": self._digests,
            "ingest": self._ingest,
            "latest": self._latest,
            "bars": self._bars,
        }
        retired: list[tuple[str, str]] = []
        for kind, row_id, row in rows:
            if kind == "articles":
                self._put_article(row)
            elif kind == "alerts":
                self._add_alert(row, own=True)
            elif kind == "ticks":
                ticks.append(row)
            elif kind == RETIRED:
                retired.append((row_id, row))
            else:
                plain[kind][row_id] = row
        await super().add_ticks(ticks)
        for key, alert_id in retired:  # after the alerts: a key in use is not retired
            super().retire_alert_key(key, alert_id)

    async def close(self) -> None:
        if not await self.flush():
            log.warning("store.rows_not_saved", rows=len(self._dirty), error=self.last_error)
        await asyncio.to_thread(self.file.close)
        await super().close()

    async def ping(self) -> bool:
        """False while the file refuses writes: ``/health`` then says ``degraded``."""
        return self.last_error is None

    def status(self) -> dict[str, Any]:
        """For ``/health``."""
        return {
            "mode": "local_file",
            "ok": self.last_error is None,
            "outbox_depth": 0,
            "file": self.file.path.name,
            "unsaved_rows": len(self._dirty),
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------ the writer
    def _save(self, kind: str, row_id: str, row: Row | None) -> None:
        self._dirty[kind, row_id] = row
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._write_dirty())

    async def _write_dirty(self) -> None:
        while self._dirty:
            if self.last_error is None:
                batch, self._dirty = self._dirty, {}
            else:
                batch = dict(islice(self._dirty.items(), RETRY_ROWS))
                self._dirty = dict(islice(self._dirty.items(), RETRY_ROWS, None))
            try:
                docs = [(kind, row_id, _dump(row)) for (kind, row_id), row in batch.items()]
                await asyncio.to_thread(self.file.write, docs)
            except BaseException as exc:
                self._dirty = {**batch, **self._dirty}  # a newer version of a row wins
                if not isinstance(exc, Exception):
                    raise
                self._failed(exc)
                return
            if self.last_error is not None:
                self.last_error = None
                log.info("store.file_writes_again", file=self.file.path.name)

    def _failed(self, exc: Exception) -> None:
        if self.last_error is None:
            log.warning(
                "store.file_write_failed",
                file=self.file.path.name,
                error=str(exc)[:200],
                effect="new rows are kept in memory only. This file alone stops nothing, but if "
                "the disk is full, local.sqlite3 fails too and polling and alerts can stop",
            )
        self.last_error = f"{type(exc).__name__}: {exc}"[:200]

    async def flush(self) -> bool:
        """Wait until every row is in the file. False when the file refuses it."""
        while self._dirty or (self._writer is not None and not self._writer.done()):
            if self._writer is None or self._writer.done():
                self._writer = asyncio.create_task(self._write_dirty())
            await asyncio.shield(self._writer)
            if self.last_error is not None:
                break
        return not self._dirty

    # ------------------------------------------------------------ writes
    async def add_ticks(self, ticks: Sequence[PriceTick]) -> None:
        await super().add_ticks(ticks)
        for t in ticks:
            self._save("ticks", _tick_id(t), t)

    async def upsert_bars(self, bars: Sequence[PriceBar]) -> None:
        changed = [b for b in bars if self._bars.get(b.bar_id) != b]  # rollups repeat bars
        await super().upsert_bars(changed)
        for b in changed:
            self._save("bars", b.bar_id, b)

    async def set_latest(self, p: LatestPrice) -> None:
        await super().set_latest(p)
        self._save("latest", p.symbol, p)

    async def upsert_article(self, a: Article) -> bool:
        is_new = await super().upsert_article(a)
        self._save("articles", a.id, self._articles[a.id])
        return is_new

    async def upsert_story(self, s: Story) -> None:
        await super().upsert_story(s)
        self._save("stories", s.id, self._stories[s.id])

    async def add_digest(self, d: Digest) -> None:
        await super().add_digest(d)
        self._save("digests", d.id, self._digests[d.id])

    async def set_ingest_state(self, s: IngestState) -> None:
        await super().set_ingest_state(s)
        self._save("ingest", s.key, s)

    def queue_rejects(self, state: IngestState) -> None:
        super().queue_rejects(state)
        self._save("ingest", state.key, state)

    def _save_alert(self, alert_id: str) -> None:
        a = self._alerts[alert_id]
        unsent = a.tier in (Tier.INTERRUPT, Tier.DIGEST_PRIORITY) and not a.is_backfill
        if not (unsent and a.seq is None):  # see the module docstring
            self._save("alerts", alert_id, a)

    async def add_alert(self, a: Alert, *, persist: Callable[[Alert], None] | None = None) -> bool:
        added = await super().add_alert(a, persist=persist)
        if added:
            self._save_alert(a.id)
        return added

    async def restore_alert(
        self, a: Alert, *, own: bool = False, persist: Callable[[Alert], None] | None = None
    ) -> bool:
        added = await super().restore_alert(a, own=own, persist=persist)
        if a.id in self._alerts:  # also when only a delivery mark was merged in
            self._save_alert(a.id)
        return added

    async def update_alert(
        self, a: Alert, *, persist: Callable[[Alert], None] | None = None
    ) -> None:
        await super().update_alert(a, persist=persist)
        self._save_alert(a.id)

    def retire_alert_key(self, key: str, alert_id: str) -> None:
        super().retire_alert_key(key, alert_id)
        if key in self._retired_keys:
            self._save(RETIRED, key, self._retired_keys[key])

    # ------------------------------------------------------------ retention
    async def compact(self, kind: str, *args: Any, **kw: Any) -> int:
        before = dict(self._collection(kind))
        n = await super().compact(kind, *args, **kw)
        if n:
            for row_id, row in self._collection(kind).items():
                if before[row_id] is not row:
                    self._save(kind, row_id, row)
        return n

    async def expire(self, now: datetime) -> int:
        ticks, bars, digests = dict(self._ticks), set(self._bars), set(self._digests)
        n = await super().expire(now)
        for sym, rows in ticks.items():  # in time order, so the expired ones come first
            for t in rows[: len(rows) - len(self._ticks[sym])]:
                self._save("ticks", _tick_id(t), None)
        for bar_id in bars.difference(self._bars):
            self._save("bars", bar_id, None)
        for digest_id in digests.difference(self._digests):
            self._save("digests", digest_id, None)
        return n


def _dump(row: Row | None) -> str | None:
    if row is None or isinstance(row, str):
        return row
    return row.model_dump_json(exclude_defaults=True)


def _text(value: Any) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


def _tick_id(t: PriceTick) -> str:
    return f"{t.symbol}|{t.ts.isoformat()}|{t.source}"
