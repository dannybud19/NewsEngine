"""Fake time waits for real worker threads (council D6).

``FakeClock`` decides that every task is waiting after a few idle turns of the event loop. A
task that waits for a worker thread (the SQLite event log, the recovery file, an embedder)
looks idle too, so fake time used to run on: a 20 ms disk write could cost ten fake minutes,
and an alert was looked for before its event-log row was committed. On a real clock those
20 ms are 20 ms, so this is a fault of the test clock, not of the engine.

:class:`WorkerJobs` counts jobs in flight and holds ``FakeClock.settle`` until they are done.
A test that blocks a thread on purpose, to prove that nobody waits for it, would never get
there: a job is waited for ``PATIENCE_S`` of real time at most, once, and then ignored.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.localdb import _RecoveryWorker
from newsengine.providers.price import yfinance

PATIENCE_S = 5.0


class WorkerJobs:
    def __init__(self) -> None:
        self.running: set[asyncio.Future[None]] = set()
        self.given_up = 0
        self.patience_s = PATIENCE_S

    def track(self, call: Callable[..., Any]) -> Callable[..., Any]:
        async def tracked(*args: Any, **kwargs: Any) -> Any:
            done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self.running.add(done)
            try:
                return await call(*args, **kwargs)
            finally:
                self.running.discard(done)
                if not done.done():
                    done.set_result(None)

        return tracked

    async def wait(self) -> bool:
        """Wait until one running job of this loop ends. False when there is none."""
        loop = asyncio.get_running_loop()
        mine = {f for f in self.running if f.get_loop() is loop}
        if not mine:
            return False
        done, _ = await asyncio.wait(
            mine, timeout=self.patience_s, return_when=asyncio.FIRST_COMPLETED
        )
        if not done:
            self.given_up += len(mine)
            self.running -= mine
        return True

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settle = FakeClock.settle

        async def settle_with_threads(clock: FakeClock, **kwargs: Any) -> None:
            await settle(clock, **kwargs)
            while await self.wait():
                await settle(clock, **kwargs)

        monkeypatch.setattr(FakeClock, "settle", settle_with_threads)
        monkeypatch.setattr(asyncio, "to_thread", self.track(asyncio.to_thread))
        monkeypatch.setattr(_RecoveryWorker, "call", self.track(_RecoveryWorker.call))
        monkeypatch.setattr(yfinance, "in_daemon_thread", self.track(yfinance.in_daemon_thread))
