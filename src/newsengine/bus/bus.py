"""In-process event bus with monotonic ``seq`` ids (ARCH 12) [O-05, O-25].

``publish`` assigns the next ``seq``, appends to the local :class:`EventLog` (memory or
SQLite, never Mongo), keeps the event in a ring buffer (1000) and hands it to every subscriber
with ``put_nowait``. A subscriber whose queue (256) is full is dropped and marked ``lagged``;
it reconnects with ``Last-Event-ID`` and catches up through :meth:`EventBus.since`. So a slow
client can never block the engine.

The bus has no Store dependency at all, which is what O-25 needs: alerts keep flowing while
Mongo is down.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import AsyncIterator
from typing import Any

from newsengine.bus.log import EventLog
from newsengine.clock import Clock
from newsengine.models import BusEvent


class SubscriberLagged(Exception):
    """The subscriber fell behind and was dropped; reconnect with the last seen seq."""


class Subscriber:
    def __init__(self, queue_size: int) -> None:
        # ``None`` is the close sentinel put by ``unsubscribe`` to wake a blocked reader
        self.queue: asyncio.Queue[BusEvent | None] = asyncio.Queue(maxsize=queue_size)
        self.lagged = False
        self.closed = False
        self.last_seq = 0

    def _offer(self, ev: BusEvent) -> bool:
        """Non-blocking hand-off. False means the queue was full."""
        try:
            self.queue.put_nowait(ev)
        except asyncio.QueueFull:
            return False
        return True

    async def get(self) -> BusEvent:
        """Next event. Raises :class:`SubscriberLagged` once a dropped subscriber has drained
        what it had, so the reader knows to reconnect and resume from ``last_seq``."""
        if self.queue.empty() and (self.lagged or self.closed):
            raise SubscriberLagged(f"resume from seq {self.last_seq}")
        ev = await self.queue.get()
        if ev is None:
            raise SubscriberLagged(f"unsubscribed; resume from seq {self.last_seq}")
        self.last_seq = ev.seq
        return ev

    def get_nowait(self) -> BusEvent | None:
        try:
            ev = self.queue.get_nowait()
        except asyncio.QueueEmpty:
            return None
        if ev is not None:
            self.last_seq = ev.seq
        return ev

    def _close(self) -> None:
        """Mark closed and wake a reader blocked in :meth:`get`. If the queue is full the
        reader is not blocked, and it sees ``closed`` once it has drained the queue."""
        self.closed = True
        with contextlib.suppress(asyncio.QueueFull):
            self.queue.put_nowait(None)

    async def __aiter__(self) -> AsyncIterator[BusEvent]:
        while True:
            try:
                yield await self.get()
            except SubscriberLagged:
                return


class EventBus:
    def __init__(
        self, log: EventLog, clock: Clock, *, buffer: int = 1000, queue_size: int = 256
    ) -> None:
        self._log = log
        self._clock = clock
        self._queue_size = queue_size
        self._ring: deque[BusEvent] = deque(maxlen=buffer)
        self._subs: list[Subscriber] = []
        self._lock = asyncio.Lock()
        self.last_seq = log.last_seq()
        self.dropped = 0  # subscribers dropped for lagging (for /health)

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    async def publish(self, type_: str, payload: dict[str, Any]) -> BusEvent:
        """Assign the next seq, log it locally, fan out without waiting on any reader."""
        async with self._lock:
            ev = BusEvent(seq=self.last_seq + 1, type=type_, ts=self._clock.now(), payload=payload)
            # Fill the alert's initial cursor under the same lock as the durable
            # append. Later reason updates keep the original alert cursor.
            if (
                type_ in ("alert", "alert_deferred", "alert_updated")
                and "seq" in ev.payload
                and ev.payload["seq"] is None
            ):
                ev.payload["seq"] = ev.seq
            await self._log.append(ev)
            self.last_seq = ev.seq
            self._ring.append(ev)
            for sub in list(self._subs):
                if not sub._offer(ev):
                    sub.lagged = True
                    self._subs.remove(sub)
                    self.dropped += 1
            return ev

    def subscribe(self) -> Subscriber:
        """Subscribe BEFORE reading the backlog with :meth:`since` (ARCH 12), then skip any
        live event with ``seq`` at or below the last backlog seq."""
        sub = Subscriber(self._queue_size)
        sub.last_seq = self.last_seq
        self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        sub._close()
        if sub in self._subs:
            self._subs.remove(sub)

    def close_subscribers(self) -> None:
        """Server shutdown: end every stream now. Readers drain what they have and stop."""
        for sub in list(self._subs):
            self.unsubscribe(sub)

    async def since(self, seq: int) -> list[BusEvent] | None:
        """Events after ``seq`` from the ring buffer, else from the log; ``None`` = gap, the
        client must resync (``GET /digest?since=``)."""
        if seq > self.last_seq or seq < 0:
            return None
        if seq == self.last_seq:
            return []
        if self._ring and seq >= self._ring[0].seq - 1:
            return [e for e in self._ring if e.seq > seq]
        return await self._log.since(seq)
