"""Time for the whole engine [O-06, O-07, O-30].

This is the only module allowed to read the wall clock or call ``asyncio.sleep`` (ruff TID251
and ``tests/unit/test_no_wallclock.py`` enforce it). Everything else takes a :class:`Clock`.

- :class:`SystemClock` is the live clock.
- :class:`FakeClock` is a deterministic clock for tests and replay. Sleepers are kept in a heap
  ordered by (monotonic due time, registration counter), so equal due times wake in the order
  they went to sleep.
- :func:`sleep_until` is the only helper for waiting until a point in time. It sleeps in chunks
  of at most 5 s and re-reads ``clock.now()`` after each chunk, so work that came due while a
  laptop slept fires within one chunk of waking (macOS monotonic clocks pause in sleep).
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

MAX_SLEEP_CHUNK_S = 5.0


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, tz-aware UTC."""
        ...

    def wall(self) -> float:
        """Epoch seconds (wake detector only)."""
        ...

    def mono(self) -> float:
        """Monotonic seconds (wake detector only)."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Primitive sleep. Callers go through :func:`sleep_until` and never pass more than 5 s."""
        ...

    async def wait_for[T](self, aw: Awaitable[T], timeout: float) -> T:
        """Await ``aw`` but give up after ``timeout`` seconds of THIS clock's time, raising
        ``TimeoutError`` and cancelling ``aw``. The only timeout primitive in the engine
        (``asyncio.wait_for`` / ``asyncio.timeout`` are banned outside this module) [P1-A]."""
        ...


class SystemClock:
    """The real clock. ``now()`` here is the only ``datetime.now`` call in ``src/``."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def wall(self) -> float:
        return time.time()

    def mono(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    async def wait_for[T](self, aw: Awaitable[T], timeout: float) -> T:
        return await asyncio.wait_for(aw, timeout)


class ScaledClock:
    """A live clock that starts at ``start`` and runs ``speed`` times faster than real time.

    For demos only (``newsengine serve --demo``): replaying a recorded day at 60x lets the
    whole pipeline run against recordings in minutes. ``now()`` = ``start`` + real elapsed x
    ``speed``; sleeps and timeouts are divided by ``speed``. Wall and monotonic readings are
    scaled the same way, so the wake detector sees no gap."""

    def __init__(self, start: datetime, speed: float = 1.0) -> None:
        _require_aware(start, "start")
        if speed <= 0:
            raise ValueError("speed must be positive")
        self.start = start.astimezone(UTC)
        self.speed = speed
        self._mono0 = time.monotonic()

    def _elapsed(self) -> float:
        return (time.monotonic() - self._mono0) * self.speed

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self._elapsed())

    def wall(self) -> float:
        return self.start.timestamp() + self._elapsed()

    def mono(self) -> float:
        return self._elapsed()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds) / self.speed)

    async def wait_for[T](self, aw: Awaitable[T], timeout: float) -> T:
        return await asyncio.wait_for(aw, timeout / self.speed)


@dataclass(order=True)
class _Sleeper:
    due_mono: float
    order: int
    future: asyncio.Future[None] = field(compare=False)


def _require_aware(t: datetime, name: str) -> None:
    if t.tzinfo is None or t.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware, got naive {t!r}")


class FakeClock:
    """Deterministic clock for tests and replay.

    ``advance(s)`` moves wall and monotonic time together and wakes due sleepers in
    (due time, tie counter) order. ``advance(s, sleep_gap=True)`` moves only the wall clock,
    like a laptop lid closed for ``s`` seconds: monotonic sleepers do not fire, but the next
    ``sleep_until`` chunk sees the new ``now()``. ``run_until(t)`` is the discrete-event driver:
    it lets every task run until idle, then jumps to the next sleeper.
    """

    def __init__(self, start: datetime, *, mono_start: float = 0.0) -> None:
        _require_aware(start, "start")
        self._now = start.astimezone(UTC)
        self._mono = mono_start
        self._heap: list[_Sleeper] = []
        self._counter = itertools.count()
        self._activity = 0  # bumps on every sleep registration (used to detect idleness)

    # ------------------------------------------------------------ Clock protocol
    def now(self) -> datetime:
        return self._now

    def wall(self) -> float:
        return self._now.timestamp()

    def mono(self) -> float:
        return self._mono

    def _register(self, seconds: float) -> asyncio.Future[None]:
        """Synchronously put a sleeper due ``seconds`` from now on the heap."""
        self._activity += 1
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, _Sleeper(self._mono + seconds, next(self._counter), fut))
        return fut

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            self._activity += 1
            await asyncio.sleep(0)
            return
        await self._register(seconds)

    async def wait_for[T](self, aw: Awaitable[T], timeout: float) -> T:
        """Timeout driven by this clock's sleepers, so tests control it with ``advance``.

        The deadline is registered synchronously when ``wait_for`` starts, before anything
        yields, so ``advance()`` right after the call already counts toward it."""
        timer = self._register(max(0.0, timeout))
        return await _race(aw, timer, timeout)

    # ------------------------------------------------------------ driving time
    @property
    def pending_sleepers(self) -> int:
        return sum(1 for s in self._heap if not s.future.done())

    def _move(self, seconds: float) -> None:
        self._mono += seconds
        self._now += timedelta(seconds=seconds)

    def _pop_live(self) -> _Sleeper | None:
        while self._heap and self._heap[0].future.done():  # cancelled sleepers
            heapq.heappop(self._heap)
        return self._heap[0] if self._heap else None

    def advance(self, seconds: float, *, sleep_gap: bool = False) -> None:
        """Move time forward by ``seconds`` and wake every sleeper due by then, in order.

        Woken tasks run the next time the event loop gets control (``await asyncio.sleep(0)``
        or :meth:`settle`). With ``sleep_gap=True`` only the wall clock moves.
        """
        if seconds < 0:
            raise ValueError("cannot move time backwards")
        if sleep_gap:
            self._now += timedelta(seconds=seconds)
            return
        target = self._mono + seconds
        while (head := self._pop_live()) is not None and head.due_mono <= target:
            heapq.heappop(self._heap)
            self._move(head.due_mono - self._mono)
            head.future.set_result(None)
        self._move(target - self._mono)

    async def settle(self, *, quiet_rounds: int = 8, max_rounds: int = 10_000) -> None:
        """Yield to the event loop until no task has gone to sleep for ``quiet_rounds`` yields."""
        quiet = 0
        for _ in range(max_rounds):
            before = self._activity
            await asyncio.sleep(0)
            quiet = quiet + 1 if self._activity == before else 0
            if quiet >= quiet_rounds:
                return

    async def run_until(self, t: datetime, *, quiet_rounds: int = 8) -> None:
        """Run the loop as a discrete-event simulation up to and including time ``t``.

        ``quiet_rounds``: how many idle yields count as "every task is waiting" before time
        jumps to the next sleeper (raise it when tasks do long chains of real awaits)."""
        _require_aware(t, "t")
        target_mono = self._mono + (t - self._now).total_seconds()
        if target_mono < self._mono:
            raise ValueError("cannot run backwards")
        await self.settle(quiet_rounds=quiet_rounds)
        while (head := self._pop_live()) is not None and head.due_mono <= target_mono:
            self._move(head.due_mono - self._mono)
            # Sleepers due at the same instant wake together, in the order they went to
            # sleep, as timers do on a real event loop.
            while (head := self._pop_live()) is not None and head.due_mono <= self._mono:
                heapq.heappop(self._heap)
                head.future.set_result(None)
            await self.settle(quiet_rounds=quiet_rounds)
        self._move(target_mono - self._mono)
        await self.settle(quiet_rounds=quiet_rounds)


async def _race[T](aw: Awaitable[T], timer: asyncio.Future[None], timeout: float) -> T:
    task: asyncio.Future[T] = asyncio.ensure_future(aw)
    pending: set[asyncio.Future[Any]] = {task, timer}
    try:
        await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        task.cancel()
        timer.cancel()
        raise
    if task.done():
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)
        return task.result()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise TimeoutError(f"timed out after {timeout} s of clock time")


async def sleep_until(clock: Clock, t: datetime, max_chunk: float = MAX_SLEEP_CHUNK_S) -> None:
    """Wait until ``clock.now() >= t``. The only wait-for-time helper in the engine [O-30].

    Sleeps in chunks of at most ``max_chunk`` seconds and re-checks ``clock.now()`` after each,
    so a wall-clock jump (laptop sleep) is noticed within one chunk.
    """
    _require_aware(t, "t")
    if max_chunk <= 0:
        raise ValueError("max_chunk must be positive")
    while True:
        remaining = (t - clock.now()).total_seconds()
        if remaining <= 0:
            return
        await clock.sleep(min(remaining, max_chunk))
