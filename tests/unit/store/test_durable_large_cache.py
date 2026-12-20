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
START_SECONDS = 5.0  # 11.85 s before the fix on the reviewer's VM, about 0.1 s after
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
    began = time.perf_counter()
    await store.init_local()
    took = time.perf_counter() - began
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert took < START_SECONDS and peak < START_PEAK_BYTES, (took, peak)
    assert await store.hot.alerts(limit=10) == []

    await store.connect()
    # Fix round 9: the run dies after the hand-over to the outbox and before the drain.
    # The next start must not load that backlog either (9.89 s and 649 MiB before).
    assert store.outbox_depth() >= ROWS
    db.close()
    db = LocalDB(tmp_path / "local.sqlite3")
    store, _ = durable(fake, db, clock)
    tracemalloc.start()
    began = time.perf_counter()
    await store.init_local()
    took = time.perf_counter() - began
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert took < START_SECONDS and peak < START_PEAK_BYTES, (took, peak)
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
    began = time.perf_counter()
    await store.init_local()
    took = time.perf_counter() - began
    assert took < START_SECONDS, took
    assert len(await store.hot.alerts(limit=2 * ROWS)) == ROWS - 1
    db.close()
