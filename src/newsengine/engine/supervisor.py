"""Supervised background tasks: a crashed child restarts alone (ARCH 16) [O-07].

Every child runs inside :meth:`Supervisor.supervised`: an ``Exception`` is logged and the
child restarts after a backoff of 1, 2, 4 ... 60 s of clock time; only ``CancelledError``
propagates. Siblings are never touched by a crash. A child that ran for ``reset_after`` seconds
before crashing starts again from the 1 s backoff. :meth:`stop` cancels every child and waits
for them (shutdown is the only place cancellation is used).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from newsengine.clock import Clock, sleep_until
from newsengine.logging import get_logger, mask_text

log = get_logger(__name__)

CoroFactory = Callable[[], Awaitable[Any]]


@dataclass
class ChildStatus:
    name: str
    running: bool = False
    restarts: int = 0
    failures: int = 0  # consecutive crashes (drives the backoff)
    last_error: str | None = None
    last_start: datetime | None = None
    last_crash: datetime | None = None
    finished: bool = False  # returned normally (not restarted)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "running": self.running,
            "restarts": self.restarts,
            "last_error": self.last_error,
            "last_start": None if self.last_start is None else self.last_start.isoformat(),
            "last_crash": None if self.last_crash is None else self.last_crash.isoformat(),
            "finished": self.finished,
        }


class Supervisor:
    def __init__(
        self,
        clock: Clock,
        *,
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 60.0,
        reset_after_s: float = 300.0,
    ) -> None:
        self.clock = clock
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.reset_after_s = reset_after_s
        self._factories: dict[str, CoroFactory] = {}
        self._status: dict[str, ChildStatus] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self.started = False

    # ------------------------------------------------------------ registry
    def add(self, name: str, coro_factory: CoroFactory) -> None:
        """Register a child. Started at once when the supervisor is already running."""
        if name in self._factories:
            raise ValueError(f"child {name!r} already registered")
        self._factories[name] = coro_factory
        self._status[name] = ChildStatus(name)
        if self.started:
            self._spawn(name)

    def _spawn(self, name: str) -> None:
        self._tasks[name] = asyncio.create_task(
            self.supervised(name, self._factories[name]), name=f"supervised:{name}"
        )

    async def start(self) -> None:
        self.started = True
        for name in self._factories:
            if name not in self._tasks:
                self._spawn(name)

    def backoff_for(self, failures: int) -> float:
        """1, 2, 4 ... capped at ``max_backoff_s`` for the 1st, 2nd, 3rd ... crash."""
        return float(min(self.max_backoff_s, self.base_backoff_s * 2 ** max(0, failures - 1)))

    async def supervised(self, name: str, factory: CoroFactory) -> None:
        st = self._status.setdefault(name, ChildStatus(name))
        while True:
            st.running = True
            st.last_start = self.clock.now()
            try:
                await factory()
            except asyncio.CancelledError:
                st.running = False
                raise
            except Exception as exc:
                st.running = False
                now = self.clock.now()
                ran = (now - st.last_start).total_seconds() if st.last_start else 0.0
                if ran >= self.reset_after_s:
                    st.failures = 0
                st.failures += 1
                st.restarts += 1
                st.last_error = mask_text(f"{type(exc).__name__}: {exc}")[:300]
                st.last_crash = now
                delay = self.backoff_for(st.failures)
                log.error(
                    "supervisor.child_crashed",
                    child=name,
                    error=type(exc).__name__,
                    detail=str(exc)[:300],
                    restart_in_s=delay,
                )
                await sleep_until(self.clock, now + timedelta(seconds=delay))
                continue
            st.running = False
            st.finished = True
            log.info("supervisor.child_finished", child=name)
            return

    # ------------------------------------------------------------ shutdown
    async def stop(self) -> None:
        """Cancel every child and wait for them; CancelledError propagates into each."""
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self.started = False

    # ------------------------------------------------------------ status
    def status(self) -> dict[str, dict[str, Any]]:
        return {name: st.as_dict() for name, st in self._status.items()}

    def alive(self) -> bool:
        """True while started and every child task is still running (or finished normally)."""
        if not self.started:
            return False
        for name, task in self._tasks.items():
            if task.done() and not self._status[name].finished:
                return False
        return True

    def task(self, name: str) -> asyncio.Task[None] | None:
        return self._tasks.get(name)
