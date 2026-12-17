"""Supervisor: a crashed child restarts alone with backoff; shutdown cancels all (P8a) [O-07]."""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, datetime, timedelta

from newsengine.clock import FakeClock
from newsengine.engine.supervisor import Supervisor

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


async def test_crashed_child_restarts_alone() -> None:
    clock = FakeClock(T0)
    sup = Supervisor(clock)
    starts: list[datetime] = []
    ticks: list[datetime] = []

    async def flaky() -> None:
        starts.append(clock.now())
        if len(starts) <= 2:
            raise RuntimeError(f"boom {len(starts)}")
        while True:
            await clock.sleep(1)

    async def sibling() -> None:
        while True:
            ticks.append(clock.now())
            await clock.sleep(1)

    sup.add("flaky", flaky)
    sup.add("sibling", sibling)
    await sup.start()
    await clock.run_until(T0 + timedelta(seconds=10))
    # 1 s, then 2 s of backoff between the starts
    assert starts == [T0, T0 + timedelta(seconds=1), T0 + timedelta(seconds=3)]
    # the sibling never stopped: one tick per second, no gap
    assert len(ticks) == 11
    assert all(b - a == timedelta(seconds=1) for a, b in itertools.pairwise(ticks))
    st = sup.status()
    assert st["flaky"]["restarts"] == 2 and st["flaky"]["running"]
    assert st["flaky"]["last_error"] == "RuntimeError: boom 2"
    assert st["sibling"]["restarts"] == 0
    assert sup.alive()
    await sup.stop()


async def test_cancel_propagates_on_shutdown() -> None:
    clock = FakeClock(T0)
    sup = Supervisor(clock)
    cancelled: list[str] = []

    def child(name: str):  # type: ignore[no-untyped-def]
        async def run() -> None:
            try:
                while True:
                    await clock.sleep(5)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise

        return run

    sup.add("a", child("a"))
    sup.add("b", child("b"))
    await sup.start()
    await clock.run_until(T0 + timedelta(seconds=7))
    tasks = [sup.task("a"), sup.task("b")]
    await sup.stop()
    assert sorted(cancelled) == ["a", "b"]
    assert all(t is not None and t.cancelled() for t in tasks)
    assert not sup.alive()
    assert sup.status()["a"]["restarts"] == 0  # a cancel is never a crash


def test_backoff_doubles_and_caps_at_60s() -> None:
    sup = Supervisor(FakeClock(T0))
    assert [sup.backoff_for(n) for n in (1, 2, 3, 4, 7, 8, 20)] == [1, 2, 4, 8, 60, 60, 60]


async def test_long_run_resets_backoff_and_finished_child_is_not_restarted() -> None:
    clock = FakeClock(T0)
    sup = Supervisor(clock, reset_after_s=60)
    starts: list[datetime] = []
    done: list[int] = []

    async def worker() -> None:
        starts.append(clock.now())
        if len(starts) == 1:
            raise RuntimeError("early crash")
        if len(starts) == 2:
            await clock.sleep(120)  # ran long enough: the next crash backs off 1 s again
            raise RuntimeError("late crash")

    async def one_shot() -> None:
        done.append(1)

    sup.add("worker", worker)
    sup.add("once", one_shot)
    await sup.start()
    await clock.run_until(T0 + timedelta(seconds=200))
    assert starts[1] - starts[0] == timedelta(seconds=1)
    assert starts[2] - starts[1] == timedelta(seconds=121)  # 120 s run + 1 s backoff
    assert done == [1] and sup.status()["once"]["finished"]
    assert sup.alive()  # a child that returned normally does not count as dead
    await sup.stop()
