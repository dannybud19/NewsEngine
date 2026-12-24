"""Heartbeat and wake detection (ARCH 3.2, 16) [O-09, O-43, D-10].

Every ``tick`` (5 s) the heartbeat compares how far the wall clock and the monotonic clock
moved since the last beat. macOS pauses the monotonic clock while the lid is closed, so a
sleep shows up as ``d_wall - d_mono > gap`` (30 s); a wall jump bigger than ``tick + gap``
(a stalled process) counts too. Either produces exactly one :class:`WakeEvent`.

:meth:`Heartbeat.check` is synchronous about the state it compares against: whichever task
calls it first after a gap (the heartbeat loop itself or a poller about to poll) reports the
wake, and the gap is never reported twice. Listeners get the event through ``on_wake``; the
engine then waits for the network (``NetworkGate``, at most 120 s), backfills the gap, judges
the current state live once and sends the "while you were away" digest.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from newsengine.bus.bus import EventBus
from newsengine.clock import Clock
from newsengine.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class WakeEvent:
    at: datetime  # wall time the gap was noticed
    since: datetime  # wall time of the last beat before the gap
    gap_s: float  # wall seconds the process was away (beyond the monotonic clock)

    def payload(self) -> dict[str, Any]:
        return {
            "kind": "wake",
            "at": self.at.isoformat(),
            "since": self.since.isoformat(),
            "gap_s": round(self.gap_s, 3),
        }


OnWake = Callable[[WakeEvent], Awaitable[None]]


class Heartbeat:
    def __init__(
        self,
        clock: Clock,
        bus: EventBus | None = None,
        tick: float = 5.0,
        gap: float = 30.0,
        *,
        on_wake: OnWake | None = None,
    ) -> None:
        if tick <= 0 or gap <= 0:
            raise ValueError("tick and gap must be positive")
        self.clock = clock
        self.bus = bus
        self.tick = tick
        self.gap = gap
        self.on_wake = on_wake
        self._wall = clock.wall()
        self._mono = clock.mono()
        self.last_beat: datetime = clock.now()
        self.beats = 0
        self.wakes: list[WakeEvent] = []

    @property
    def last_wake(self) -> WakeEvent | None:
        return self.wakes[-1] if self.wakes else None

    def beat(self) -> WakeEvent | None:
        """Record a beat; return a WakeEvent when the time since the last beat shows a gap."""
        wall, mono, now = self.clock.wall(), self.clock.mono(), self.clock.now()
        d_wall = wall - self._wall
        d_mono = mono - self._mono
        since = self.last_beat
        self._wall, self._mono, self.last_beat = wall, mono, now
        self.beats += 1
        if d_wall - d_mono > self.gap or d_wall > self.tick + self.gap:
            away = max(d_wall - d_mono, d_wall - self.tick)
            ev = WakeEvent(at=now, since=since, gap_s=away)
            self.wakes.append(ev)
            log.info("wake.detected", gap_s=round(away, 1), since=since.isoformat())
            return ev
        return None

    async def check(self) -> WakeEvent | None:
        """``beat()`` plus the ``on_wake`` callback and a ``status`` bus event.

        The callback comes first: publishing waits for the event log, and a price poll that
        ran in between would mark the gap as covered before the catch-up was asked for."""
        ev = self.beat()
        if ev is not None:
            if self.on_wake is not None:
                await self.on_wake(ev)
            if self.bus is not None:
                await self.bus.publish("status", ev.payload())
        return ev

    def healthy(self, now: datetime | None = None) -> bool:
        """Liveness: the last beat is no older than 3 ticks (``/healthz``)."""
        now = now or self.clock.now()
        return (now - self.last_beat).total_seconds() <= 3 * self.tick

    async def run(self) -> None:
        """Beat every ``tick`` seconds forever (a supervised engine task)."""
        while True:
            await self.check()
            await self.clock.sleep(self.tick)
