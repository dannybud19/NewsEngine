from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from newsengine.clock import Clock, FakeClock, SystemClock, sleep_until

T0 = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)


async def test_fake_clock_resolves_sleepers_in_order() -> None:
    clock = FakeClock(T0)
    woke: list[str] = []

    async def sleeper(name: str, s: float) -> None:
        await clock.sleep(s)
        woke.append(name)

    tasks = [
        asyncio.create_task(sleeper("10", 10)),
        asyncio.create_task(sleeper("5a", 5)),
        asyncio.create_task(sleeper("5b", 5)),
    ]
    await clock.settle()
    assert woke == []
    clock.advance(10)
    await asyncio.gather(*tasks)
    assert woke == ["5a", "5b", "10"]
    assert clock.now() == T0 + timedelta(seconds=10)


async def test_advance_partial_only_wakes_due() -> None:
    clock = FakeClock(T0)
    woke: list[float] = []

    async def sleeper(s: float) -> None:
        await clock.sleep(s)
        woke.append(s)

    tasks = [asyncio.create_task(sleeper(s)) for s in (3, 8)]
    await clock.settle()
    clock.advance(5)
    await clock.settle()
    assert woke == [3]
    assert clock.pending_sleepers == 1
    clock.advance(3)
    await asyncio.gather(*tasks)
    assert woke == [3, 8]


async def test_sleep_until_chunks_at_5s() -> None:
    clock = FakeClock(T0)
    calls: list[float] = []
    real_sleep = clock.sleep

    async def spy(seconds: float) -> None:
        calls.append(seconds)
        await real_sleep(seconds)

    clock.sleep = spy  # type: ignore[method-assign]
    task = asyncio.create_task(sleep_until(clock, T0 + timedelta(seconds=60)))
    await clock.run_until(T0 + timedelta(seconds=60))
    assert task.done()
    assert len(calls) == 12
    assert all(c <= 5.0 for c in calls)


async def test_sleep_until_fires_after_wall_jump() -> None:
    clock = FakeClock(T0)
    task = asyncio.create_task(sleep_until(clock, T0 + timedelta(minutes=30)))
    await clock.settle()
    assert not task.done()
    # Laptop lid closed for an hour: wall time jumps, monotonic sleepers do not fire.
    clock.advance(3600, sleep_gap=True)
    await clock.settle()
    assert not task.done()
    # The in-flight chunk (<= 5 s) ends and the re-check sees the new wall time.
    clock.advance(5)
    await clock.settle()
    assert task.done()


async def test_run_until_drives_discrete_events() -> None:
    start = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)  # 04:00 New York
    end = start + timedelta(hours=16)  # 20:00 New York
    clock = FakeClock(start)
    ticks = 0

    async def poller() -> None:
        nonlocal ticks
        due = clock.now()
        while True:
            due += timedelta(seconds=60)
            await sleep_until(clock, due)
            ticks += 1

    task = asyncio.create_task(poller())
    # Only one sleeper, with no intermediate awaits before registering the next tick.
    await clock.run_until(end, quiet_rounds=1)
    task.cancel()
    assert ticks == 960
    assert clock.now() == end


async def test_sleep_until_past_time_returns_immediately() -> None:
    clock = FakeClock(T0)
    await sleep_until(clock, T0 - timedelta(seconds=1))
    await clock.sleep(0)
    assert clock.now() == T0


async def test_cancelled_sleeper_is_skipped() -> None:
    clock = FakeClock(T0)
    task = asyncio.create_task(clock.sleep(10))
    await clock.settle()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    clock.advance(20)
    assert clock.pending_sleepers == 0


def test_fake_clock_rejects_naive_and_backwards() -> None:
    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 12, 17, 9, 0))  # noqa: DTZ001
    clock = FakeClock(T0)
    with pytest.raises(ValueError):
        clock.advance(-1)


async def test_run_until_and_sleep_until_validate() -> None:
    clock = FakeClock(T0)
    with pytest.raises(ValueError):
        await clock.run_until(T0 - timedelta(seconds=1))
    with pytest.raises(ValueError):
        await sleep_until(clock, datetime(2026, 12, 17, 9, 0))  # noqa: DTZ001
    with pytest.raises(ValueError):
        await sleep_until(clock, T0, max_chunk=0)


def test_wall_and_mono_track_advance() -> None:
    clock = FakeClock(T0, mono_start=100.0)
    clock.advance(10)
    assert clock.mono() == 110.0
    assert clock.wall() == (T0 + timedelta(seconds=10)).timestamp()
    clock.advance(50, sleep_gap=True)
    assert clock.mono() == 110.0
    assert clock.wall() == (T0 + timedelta(seconds=60)).timestamp()


async def test_system_clock_is_aware_and_sleeps() -> None:
    clock: Clock = SystemClock()
    assert isinstance(clock, Clock)
    now = clock.now()
    assert now.tzinfo is not None
    assert clock.wall() > 0
    m = clock.mono()
    await clock.sleep(0)
    assert clock.mono() >= m


async def test_fake_wait_for_times_out_on_clock_time() -> None:
    clock = FakeClock(T0)
    slow_done = False

    async def slow() -> str:
        nonlocal slow_done
        await clock.sleep(30)
        slow_done = True
        return "late"

    waiter = asyncio.create_task(clock.wait_for(slow(), 8))
    await clock.settle()
    clock.advance(7.9)
    await clock.settle()
    assert not waiter.done()
    clock.advance(0.1)
    await clock.settle()
    with pytest.raises(TimeoutError):
        await waiter
    clock.advance(60)
    await clock.settle()
    assert slow_done is False  # the inner work was cancelled
    assert clock.pending_sleepers == 0


async def test_fake_wait_for_returns_result_before_deadline() -> None:
    clock = FakeClock(T0)

    async def quick() -> int:
        await clock.sleep(2)
        return 42

    waiter = asyncio.create_task(clock.wait_for(quick(), 8))
    await clock.run_until(T0 + timedelta(seconds=3))
    assert await waiter == 42
    assert clock.pending_sleepers == 0  # timer sleeper cleaned up


async def test_fake_wait_for_propagates_errors_and_cancel() -> None:
    clock = FakeClock(T0)

    async def boom() -> None:
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        await clock.wait_for(boom(), 5)

    waiter = asyncio.create_task(clock.wait_for(clock.sleep(100), 50))
    await clock.settle()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await clock.settle()
    assert clock.pending_sleepers == 0


async def test_system_wait_for() -> None:
    clock = SystemClock()

    async def value() -> int:
        return 7

    assert await clock.wait_for(value(), 1) == 7


async def test_wait_for_deadline_starts_at_call() -> None:
    """Review N3: the timeout counts from the moment wait_for starts, not one loop turn later."""
    clock = FakeClock(T0)

    async def slow() -> None:
        await clock.sleep(100)

    waiter = asyncio.create_task(clock.wait_for(slow(), 5))
    await asyncio.sleep(0)  # one turn: the waiter has started
    clock.advance(5)
    await clock.settle()
    assert waiter.done()
    with pytest.raises(TimeoutError):
        await waiter
    assert clock.now() == T0 + timedelta(seconds=5)
