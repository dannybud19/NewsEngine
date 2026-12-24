"""Fake time waits for worker threads, and gives up on one that is stuck on purpose."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest

from newsengine.bus import EventBus
from newsengine.bus.log import SqliteEventLog
from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from tests.fakes.threads import WorkerJobs

START = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


async def test_a_slow_disk_write_costs_no_fake_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the wait, the five minutes below pass before the row is committed."""
    clock = FakeClock(START)
    db = LocalDB(tmp_path / "local.sqlite3")
    write = LocalDB.execute_sync
    landed: list[datetime] = []

    def slow(self: LocalDB, sql: str, params: tuple = ()) -> int:
        time.sleep(0.05)
        rows = write(self, sql, params)
        landed.append(clock.now())
        return rows

    monkeypatch.setattr(LocalDB, "execute_sync", slow)
    bus = EventBus(SqliteEventLog(db), clock)

    async def ticking() -> None:
        while True:
            await clock.sleep(5)

    ticker = asyncio.create_task(ticking())
    publishing = asyncio.create_task(bus.publish("alert", {}))
    await clock.run_until(START + timedelta(minutes=5))
    ticker.cancel()
    assert publishing.done() and landed == [START]
    db.close()


async def test_a_stuck_thread_is_given_up_on(worker_jobs: WorkerJobs) -> None:
    worker_jobs.patience_s = 0.05
    release = Event()
    clock = FakeClock(START)
    stuck = asyncio.create_task(asyncio.to_thread(release.wait, 10))
    await clock.run_until(START + timedelta(minutes=5))
    assert not stuck.done() and worker_jobs.given_up == 1
    release.set()
    assert await stuck
