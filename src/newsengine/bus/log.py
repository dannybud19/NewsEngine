"""Event log behind the bus and the SSE replay (ARCH 12, 14.3) [O-05, O-25].

The log is local and fast: memory for tests and replay, SQLite (``bus_events`` in
``state/local.sqlite3``) for serve mode. It is never Mongo, so a Mongo outage can never block a
publish (O-25). Sequence numbers are monotonic and never go backwards, even across restarts.

``since(seq)`` returns every event after ``seq``, or ``None`` when the log can no longer prove
it has them all (pruned away, or ``seq`` is ahead of the log): the client must resync.
"""

from __future__ import annotations

import json
from collections import deque
from datetime import datetime
from typing import Protocol, runtime_checkable

from newsengine.localdb import LocalDB
from newsengine.models import BusEvent


@runtime_checkable
class EventLog(Protocol):
    async def append(self, ev: BusEvent) -> None: ...
    async def since(self, seq: int) -> list[BusEvent] | None: ...
    def last_seq(self) -> int: ...


def _check_next(last: int, ev: BusEvent) -> None:
    if ev.seq <= last:
        raise ValueError(f"seq must increase: got {ev.seq} after {last}")


class MemoryEventLog:
    """In-memory log, optionally bounded (oldest events fall off; ``since`` then reports gaps)."""

    def __init__(self, maxlen: int | None = None) -> None:
        self._events: deque[BusEvent] = deque(maxlen=maxlen)
        self._last = 0

    async def append(self, ev: BusEvent) -> None:
        _check_next(self._last, ev)
        self._events.append(ev)
        self._last = ev.seq

    async def since(self, seq: int) -> list[BusEvent] | None:
        if seq > self._last or seq < 0:
            return None
        if self._events and seq < self._events[0].seq - 1:
            return None
        if not self._events and seq < self._last:
            return None
        return [e for e in self._events if e.seq > seq]

    def last_seq(self) -> int:
        return self._last


class SqliteEventLog:
    """``bus_events`` table in the local SQLite file. Survives restarts; seq continues."""

    def __init__(self, localdb: LocalDB) -> None:
        self._db = localdb
        rows = localdb.fetch_sync("SELECT COALESCE(MAX(seq), 0) FROM bus_events")
        self._last = int(rows[0][0])
        floor = localdb.kv_get("bus:last_seq")  # survives pruning the whole table
        if floor is not None:
            self._last = max(self._last, int(floor))

    async def append(self, ev: BusEvent) -> None:
        _check_next(self._last, ev)
        await self._db.execute(
            "INSERT INTO bus_events (seq, type, ts, payload) VALUES (?, ?, ?, ?)",
            (ev.seq, ev.type, ev.ts.isoformat(), json.dumps(ev.model_dump(mode="json")["payload"])),
        )
        self._last = ev.seq

    async def since(self, seq: int) -> list[BusEvent] | None:
        if seq > self._last or seq < 0:
            return None
        rows = await self._db.fetch(
            "SELECT MIN(seq) FROM bus_events",
        )
        first = rows[0][0]
        if first is None:
            return [] if seq == self._last else None
        if seq < int(first) - 1:
            return None
        rows = await self._db.fetch(
            "SELECT seq, type, ts, payload FROM bus_events WHERE seq > ? ORDER BY seq", (seq,)
        )
        return [
            BusEvent(seq=r[0], type=r[1], ts=datetime.fromisoformat(r[2]), payload=json.loads(r[3]))
            for r in rows
        ]

    def last_seq(self) -> int:
        return self._last

    async def prune(self, keep_last: int) -> int:
        """Drop all but the newest ``keep_last`` events. The seq floor is kept in ``kv`` so
        numbering never restarts. Returns rows deleted."""
        self._db.kv_set("bus:last_seq", str(self._last))
        return await self._db.execute(
            "DELETE FROM bus_events WHERE seq <= ?", (self._last - max(0, keep_last),)
        )
