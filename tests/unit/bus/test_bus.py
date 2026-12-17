"""EventBus: seq ids, never blocked by slow readers or Mongo (ARCH 12) [O-05, O-25]."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from newsengine.bus.bus import EventBus, SubscriberLagged
from newsengine.bus.log import MemoryEventLog, SqliteEventLog
from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB


async def test_seq_strictly_increasing_and_since(fake_clock: FakeClock) -> None:
    bus = EventBus(MemoryEventLog(), fake_clock)
    seqs = [(await bus.publish("ticker", {"i": i})).seq for i in range(5)]
    assert seqs == [1, 2, 3, 4, 5]
    assert bus.last_seq == 5
    got = await bus.since(2)
    assert got is not None and [e.seq for e in got] == [3, 4, 5]
    assert await bus.since(5) == []
    first = (await bus.since(0)) or []
    assert first[0].ts == fake_clock.now()


async def test_concurrent_publishes_get_unique_ordered_seqs(fake_clock: FakeClock) -> None:
    bus = EventBus(SqliteEventLog(LocalDB()), fake_clock)
    events = await asyncio.gather(*(bus.publish("t", {"i": i}) for i in range(50)))
    assert sorted(e.seq for e in events) == list(range(1, 51))


async def test_subscriber_receives_in_order(fake_clock: FakeClock) -> None:
    bus = EventBus(MemoryEventLog(), fake_clock)
    sub = bus.subscribe()
    for i in range(3):
        await bus.publish("alert", {"i": i})
    assert [(await sub.get()).seq for _ in range(3)] == [1, 2, 3]
    assert sub.last_seq == 3
    bus.unsubscribe(sub)
    assert bus.subscribers == 0
    with pytest.raises(SubscriberLagged):
        await sub.get()


async def test_slow_subscriber_dropped_publisher_not_blocked(fake_clock: FakeClock) -> None:
    bus = EventBus(MemoryEventLog(), fake_clock, queue_size=2)
    slow = bus.subscribe()
    fast = bus.subscribe()
    for i in range(5):
        # publish never waits on a reader: each call finishes without yielding to them
        await asyncio.wait_for(bus.publish("alert", {"i": i}), timeout=1)
        while fast.get_nowait() is not None:
            pass
    assert slow.lagged
    assert not fast.lagged
    assert bus.subscribers == 1
    assert bus.dropped == 1
    # the dropped reader drains what it had, then is told to reconnect from its last seq
    got = [e.seq async for e in slow]
    assert got == [1, 2]
    with pytest.raises(SubscriberLagged):
        await slow.get()
    backlog = await bus.since(slow.last_seq)
    assert backlog is not None and [e.seq for e in backlog] == [3, 4, 5]


async def test_publish_does_not_await_mongo(fake_clock: FakeClock) -> None:
    class HangingStore:
        async def add_alert(self, *_: object) -> bool:
            await asyncio.Event().wait()  # never returns, like Mongo during an outage
            return True

    params = inspect.signature(EventBus.__init__).parameters
    assert set(params) == {"self", "log", "clock", "buffer", "queue_size"}  # no store at all
    store = HangingStore()
    pending = asyncio.ensure_future(store.add_alert())
    bus = EventBus(MemoryEventLog(), fake_clock)
    ev = await asyncio.wait_for(bus.publish("alert", {"id": "a1"}), timeout=1)
    assert ev.seq == 1
    assert not pending.done()
    pending.cancel()


async def test_since_gap_returns_none(fake_clock: FakeClock) -> None:
    bus = EventBus(MemoryEventLog(maxlen=5), fake_clock, buffer=3)
    for i in range(10):
        await bus.publish("t", {"i": i})
    assert await bus.since(1) is None  # older than ring and log: resync
    via_log = await bus.since(5)
    assert via_log is not None and [e.seq for e in via_log] == [6, 7, 8, 9, 10]
    via_ring = await bus.since(8)
    assert via_ring is not None and [e.seq for e in via_ring] == [9, 10]
    assert await bus.since(11) is None


async def test_seq_continues_after_restart(fake_clock: FakeClock, tmp_path: Path) -> None:
    path = tmp_path / "local.sqlite3"
    bus = EventBus(SqliteEventLog(LocalDB(path)), fake_clock)
    for i in range(3):
        await bus.publish("t", {"i": i})
    bus2 = EventBus(SqliteEventLog(LocalDB(path)), fake_clock)
    assert (await bus2.publish("t", {})).seq == 4
    older = await bus2.since(1)  # ring is empty after restart: served from the log
    assert older is not None and [e.seq for e in older] == [2, 3, 4]


async def test_unsubscribe_wakes_blocked_reader(fake_clock: FakeClock) -> None:
    bus = EventBus(MemoryEventLog(), fake_clock)
    sub = bus.subscribe()
    await bus.publish("alert", {"i": 1})
    assert (await sub.get()).seq == 1
    reader = asyncio.ensure_future(sub.get())  # blocks on an empty queue
    await asyncio.sleep(0)
    assert not reader.done()
    bus.unsubscribe(sub)
    with pytest.raises(SubscriberLagged):
        await asyncio.wait_for(reader, timeout=1)
    assert sub.closed and sub.last_seq == 1
    with pytest.raises(SubscriberLagged):
        await sub.get()


async def test_unsubscribe_with_full_queue_drains_then_stops(fake_clock: FakeClock) -> None:
    bus = EventBus(MemoryEventLog(), fake_clock, queue_size=2)
    sub = bus.subscribe()
    await bus.publish("a", {})
    await bus.publish("b", {})
    bus.unsubscribe(sub)  # queue full: no room for the sentinel, reader is not blocked
    assert [e.seq async for e in sub] == [1, 2]
