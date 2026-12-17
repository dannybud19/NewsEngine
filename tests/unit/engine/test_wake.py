"""Heartbeat wake detection (P8a) [O-09, ARCH 3.2]."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from newsengine.bus.bus import EventBus
from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.engine.wake import Heartbeat, WakeEvent

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


async def _status(log: MemoryEventLog) -> list[dict[str, object]]:
    return [e.payload for e in await log.since(0) or [] if e.type == "status"]


async def test_sleep_gap_emits_one_wake_event() -> None:
    clock = FakeClock(T0)
    log = MemoryEventLog()
    seen: list[WakeEvent] = []

    async def on_wake(ev: WakeEvent) -> None:
        seen.append(ev)

    hb = Heartbeat(clock, EventBus(log, clock), tick=5, gap=30, on_wake=on_wake)
    task = asyncio.create_task(hb.run())
    await clock.run_until(T0 + timedelta(seconds=20))
    clock.advance(3 * 3600, sleep_gap=True)  # lid closed for 3 hours
    await clock.run_until(clock.now() + timedelta(seconds=60))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(seen) == 1 and len(hb.wakes) == 1
    ev = seen[0]
    assert 3 * 3600 - 10 <= ev.gap_s <= 3 * 3600 + 10
    assert ev.at >= T0 + timedelta(hours=3)
    wakes = [p for p in await _status(log) if p["kind"] == "wake"]
    assert len(wakes) == 1


async def test_normal_ticks_no_wake() -> None:
    clock = FakeClock(T0)
    hb = Heartbeat(clock, None, tick=5, gap=30)
    task = asyncio.create_task(hb.run())
    await clock.run_until(T0 + timedelta(hours=2))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert hb.wakes == []
    assert hb.beats >= 2 * 3600 / 5
    assert hb.healthy()


async def test_gap_reported_once_whoever_checks_first() -> None:
    clock = FakeClock(T0)
    hb = Heartbeat(clock, None, tick=5, gap=30)
    hb.beat()
    clock.advance(3600, sleep_gap=True)
    clock.advance(2)
    first = await hb.check()  # e.g. a poller about to poll
    second = await hb.check()  # the heartbeat loop a moment later
    assert first is not None and second is None
    assert not hb.healthy(T0 + timedelta(hours=2))  # no beat for an hour: /healthz 503
