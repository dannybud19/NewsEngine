"""The reviewers' 100,001 delivered alerts in the local cache, at full size (fix round 8):
the local start stays quick and small [D-02], and every row reaches Mongo before any is
dropped [O-41]. Slow: runs in ``make check-all``. The scaled-down fast cases are in
``tests/unit/engine/test_outage_round8.py``."""

from __future__ import annotations

import time
import tracemalloc
from datetime import timedelta
from pathlib import Path

import pytest

from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from tests.fakes.fake_mongo import FakeMongo
from tests.unit.store.test_durable import NOW, alert, durable, remote_on

ROWS = 100_001
START_SECONDS = 5.0  # of this process's own CPU time: 11.85 s before the fix on the
# reviewer's VM, about 0.1 s after. Other work on the machine does not count against it
# (a wall-clock bound of 5 s failed once at 6.95 s on a loaded VM, 3.0 s to 4.2 s alone).
HOT_START_SECONDS = 8.0  # with every row inside the hot window: about 16 s before, 2 s to 4 s after
START_WALL_SECONDS = 30.0  # the wall clock, loose: only a start that hangs fails it
START_STATEMENTS = 10  # SQL statements of one local start: a fixed few, not one per row


class Start:
    """One local start, measured by the work done as well as by the time taken."""

    def __init__(self, db: LocalDB) -> None:
        self.db, self.statements = db, 0

    def __enter__(self) -> Start:
        self.db._conn.set_trace_callback(self._count)
        self.wall, self.cpu = time.perf_counter(), time.process_time()
        return self

    def _count(self, _sql: str) -> None:
        self.statements += 1

    def __exit__(self, *_: object) -> None:
        self.cpu = time.process_time() - self.cpu
        self.wall = time.perf_counter() - self.wall
        self.db._conn.set_trace_callback(None)

    def check(self, seconds: float = START_SECONDS) -> None:
        assert self.cpu < seconds and self.wall < START_WALL_SECONDS, (self.cpu, self.wall)
        assert self.statements <= START_STATEMENTS, self.statements


START_PEAK_BYTES = 64 * 2**20  # 625 MiB before the fix


@pytest.mark.slow
async def test_100_001_cached_alerts_start_fast_and_all_reach_mongo(tmp_path: Path) -> None:
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "local.sqlite3")
    rows = []
    for i in range(ROWS):
        a = alert(i, created_at=NOW - timedelta(hours=80, seconds=i))
        rows.append((a.id, a.created_at.isoformat(), a.model_dump_json()))
    conn = db._conn  # one transaction: the cache of an earlier version, no queued mark
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO recent_alerts (id, created, doc) VALUES (?, ?, ?)", rows)
    conn.execute("COMMIT")
    del rows
    fake = FakeMongo()
    store, _ = durable(fake, db, clock)

    tracemalloc.start()
    with Start(db) as start:
        await store.init_local()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    start.check()
    assert peak < START_PEAK_BYTES, peak
    assert await store.hot.alerts(limit=10) == []

    await store.connect()
    # Fix round 9: the run dies after the hand-over to the outbox and before the drain.
    # The next start must not load that backlog either (9.89 s and 649 MiB before).
    assert store.outbox_depth() >= ROWS
    db.close()
    db = LocalDB(tmp_path / "local.sqlite3")
    store, _ = durable(fake, db, clock)
    tracemalloc.start()
    with Start(db) as start:
        await store.init_local()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    start.check()
    assert peak < START_PEAK_BYTES, peak
    assert await store.hot.alerts(limit=10) == []
    plan = db.fetch_sync("EXPLAIN QUERY PLAN SELECT 1 FROM recent_alerts WHERE queued = 0 LIMIT 1")
    assert "recent_alerts_unqueued" in str(plan)

    await store.connect()
    for _ in range(400):
        await store.drain()
        store._maybe_evict()
        if store.outbox_depth() == 0 and not store._unqueued_alerts():
            break
    assert store.dead == 0 and store.outbox_depth() == 0
    assert len(await remote_on(fake).alerts(limit=2 * ROWS)) == ROWS
    clock.advance(16 * 60)
    store._maybe_evict()
    assert db.fetch_sync("SELECT count(*) FROM recent_alerts") == [(0,)]
    db.close()


@pytest.mark.slow
async def test_100_000_alerts_inside_the_hot_window_start_fast(tmp_path: Path) -> None:
    """Fix round 9: the rows of the hot window are all loaded, each parsed once and kept
    as parsed (11.9 s on the reviewer's VM while each was copied again, about 2 s after)."""
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "local.sqlite3")
    rows = []
    for i in range(ROWS - 1):
        a = alert(i, created_at=NOW - timedelta(seconds=i))
        rows.append((a.id, a.created_at.isoformat(), a.model_dump_json()))
    conn = db._conn
    conn.execute("BEGIN")
    conn.executemany(
        "INSERT INTO recent_alerts (id, created, doc, queued) VALUES (?, ?, ?, 1)", rows
    )
    conn.execute("COMMIT")
    del rows
    store, _ = durable(FakeMongo(), db, clock)
    with Start(db) as start:
        await store.init_local()
    start.check(HOT_START_SECONDS)
    assert len(await store.hot.alerts(limit=2 * ROWS)) == ROWS - 1
    db.close()
