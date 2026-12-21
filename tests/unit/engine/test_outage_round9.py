"""Fix round 9 (PR #25 review of ba3e625): the reviewer's sequences, through
``Engine.start()`` with the real ``DurableStore`` and the one shared ``local.sqlite3``."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.models import IngestState
from newsengine.scoring import gates as gates_mod
from newsengine.scoring.gates import ARMS_KEY
from newsengine.store.durable import QUEUE_PAGE
from newsengine.store.memory import InMemoryStore
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket
from tests.unit.engine.test_outage_invariants import Watch
from tests.unit.engine.test_outage_merge import DAYS, new_alerts, spread
from tests.unit.engine.test_outage_restart import MIN, Box
from tests.unit.engine.test_outage_round8 import GROUP, old_cache
from tests.unit.store.test_durable import NOW, alert, durable, remote_on

SEC = timedelta(seconds=1)


@pytest.mark.parametrize("day", DAYS[1:])
async def test_r9_1_group_row_of_an_earlier_version_with_a_late_join(
    tmp_path: Path, day: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A market-wide row written before members were dated (no ``member joined`` line)
    is loaded by this version, and GOOGL joins inside the window, which adds one dated
    line. After a restart without the snapshot the three first members still count as
    delivered: nothing is pushed again."""
    clock = FakeClock(day)
    fake = FakeMongo()
    market = FakeMarket(clock)
    for sym in GROUP:
        market.set_move(sym, day, 4.5)
    market.set_move("GOOGL", day + 6 * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)

    async def pushed() -> list[str]:  # the row itself changes when GOOGL joins
        return [p.payload["kind"] + ":" + p.payload["id"] for p in new_alerts(await box.events())]

    with monkeypatch.context() as earlier:  # the row as the earlier version wrote it
        earlier.setattr(gates_mod, "_joined", lambda *_: "market_wide:member")
        await box.start()
        await clock.run_until(day + 5 * MIN)
        first = await pushed()
        assert len(first) == 1 and first[0].startswith("market_wide:")
        await box.stop()
    await box.start()
    try:
        with monkeypatch.context() as round9:  # the join as the round 9 version wrote it:
            # only the joiner is dated (later versions date the earlier members too)
            round9.setattr(gates_mod.AlertGates, "_date_earlier_members", lambda *_: None)
            await clock.run_until(day + 17 * MIN)
        assert await pushed() == first
        [row] = await remote_on(fake).alerts()
        assert row.members == [*GROUP, "GOOGL"]
        assert len([ln for ln in row.gate_trace if ln.startswith("member joined")]) == 1
        await box.stop()
        (box.state / SNAPSHOT_FILE).unlink()
        await box.start()
        await clock.run_until(day + 30 * MIN)
        assert await pushed() == first
        assert len(await remote_on(fake).alerts()) == 1
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_r9_2_reset_recorded_in_mongo_rearms_after_sqlite_is_lost(
    tmp_path: Path, day: datetime
) -> None:
    """NVDA alerts on a raised arm during an outage, Mongo returns, NVDA resets and
    Mongo records the next arm. The run dies before the next snapshot and SQLite is
    lost. The reset is known history: the next 4% crossing alerts."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 0.0)
    market.set_move("NVDA", day + 4 * MIN, 4.5)
    market.set_move("NVDA", day + 18 * MIN, 0.0)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 9 * MIN)
        fake.down = False
        await clock.run_until(day + 17 * MIN)
        [first] = await watch.settled()
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "before_reset.json")
        arm = first.payload["arm"]

        async def recorded() -> int:
            rec = await remote_on(fake).get_ingest_state(ARMS_KEY)
            return 0 if rec is None else json.loads(rec.cursor or "{}")["arms"].get("NVDA", 0)

        while await recorded() <= arm:
            assert clock.now() < day + 21 * MIN, "Mongo never recorded the reset"
            await clock.run_until(clock.now() + SEC)
        market.set_move("NVDA", clock.now(), 4.5)
        await box.stop(crash=True)
        shutil.copy(tmp_path / "before_reset.json", box.state / SNAPSHOT_FILE)
        box.lose_sqlite()
        await box.start()
        await clock.run_until(day + 29 * MIN)
        pushes = await watch.settled()
        assert len(pushes) == 2 and pushes[0] == first
        assert pushes[1].payload["arm"] == arm + 1
        assert len(await remote_on(fake).alerts()) == 2
    finally:
        await box.stop()


async def test_r9_4_restart_between_hand_over_and_drain_stays_bounded(tmp_path: Path) -> None:
    """Old cached alerts were handed to the outbox and the run died before the drain.
    The next start does not load them into the hot store, and they still reach Mongo."""
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "local.sqlite3")
    old_cache(db, 50)
    fake = FakeMongo()
    store, _ = durable(fake, db, clock)
    await store.init_local()
    await store.connect()
    assert store.outbox_depth() >= 50  # handed over, not drained
    recent = alert(1000, created_at=NOW - timedelta(minutes=5))
    await store.add_alert(recent)  # a pending write of the hot window is still replayed
    more = QUEUE_PAGE + 20  # and so is every page of them
    for n in range(more):
        await store.set_ingest_state(IngestState(key=f"probe:{n}", last_success=NOW))
    db.close()

    db = LocalDB(tmp_path / "local.sqlite3")
    again, _ = durable(fake, db, clock)
    await again.init_local()
    assert [a.id for a in await again.hot.alerts(limit=1000)] == [recent.id]
    assert await again.hot.get_ingest_state(f"probe:{more - 1}") is not None
    plan = db.fetch_sync("EXPLAIN QUERY PLAN SELECT 1 FROM recent_alerts WHERE queued = 0 LIMIT 1")
    assert "recent_alerts_unqueued" in str(plan)  # the check does not scan handed-over rows
    await again.connect()
    await again.drain()
    assert again.dead == 0 and again.outbox_depth() == 0
    assert len(await remote_on(fake).alerts(limit=1000)) == 51
    db.close()


def rows(events: list[Any]) -> list[tuple[str, list[str], str]]:
    return [
        (p.payload["kind"], p.payload["tickers"], p.payload["tier"]) for p in new_alerts(events)
    ]


@pytest.mark.parametrize(
    ("day", "lose", "nvda_reset", "down_first"),
    spread(
        DAYS[:2],
        ["snapshot", "none"],
        ["before_stop", "after_start", "never"],
        [True, False],
        fast=2,
        keep={
            (DAYS[1], "snapshot", "never", True),
            (DAYS[0], "snapshot", "before_stop", True),
            (DAYS[1], "snapshot", "after_start", True),
        },
    ),
)
async def test_r9_5_market_wide_members_do_not_repeat_after_restart(
    tmp_path: Path, day: datetime, lose: str, nvda_reset: str, down_first: bool
) -> None:
    """The full reviewer's 24 variants. Three stocks cross in one poll and make one
    market-wide alert; the outbox row written first names only the leader's join, the
    cache row all three. After a clean stop and a start with Mongo down, AAPL and MSFT
    (which never moved again) are not alerted again and no second group goes out."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = down_first
    market = FakeMarket(clock)
    for sym in GROUP:
        market.set_move(sym, day, 0.0)
        market.set_move(sym, day + 4 * MIN, 4.5)
    if nvda_reset == "before_stop":
        market.set_move("NVDA", day + 10 * MIN, 0.0)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(day + 14 * MIN + 40 * SEC)
        before = rows(await box.events())
        assert [r[0] for r in before] == ["market_wide"]
        await box.stop()
        if lose == "snapshot":
            box.lose_snapshot()
        fake.down = True
        await box.start()
        t = clock.now()
        if nvda_reset == "after_start":
            market.set_move("NVDA", t + 2 * MIN, 0.0)
        if nvda_reset != "never":
            market.set_move("NVDA", t + 6 * MIN, 4.6)
        await clock.run_until(t + 20 * MIN)
        after = rows(await box.events())[len(before) :]
        assert not [r for r in after if r[0] == "market_wide" or r[1][0] != "NVDA"], after
        assert len(after) == int(nvda_reset != "never")
    finally:
        await box.stop()


@pytest.mark.parametrize("group", [False, True])
async def test_r9_2_variant_with_both_files_lost_is_unchanged(tmp_path: Path, group: bool) -> None:
    """The reviewer's variant with three faults, kept for the owner to decide: one outage,
    a reset recorded in Mongo, then the snapshot and SQLite both lost. This pins what
    ba3e625 does there (the second crossing is not alerted), so that fix round 9 does not
    change it in passing. With either file left the crossing is alerted."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    for sym in GROUP if group else ("NVDA",):
        market.set_move(sym, day, 0.0)
        market.set_move(sym, day + 4 * MIN, 4.5)
    market.set_move("NVDA", day + 18 * MIN, 0.0)
    market.set_move("NVDA", day + 24 * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(day + 9 * MIN)
        fake.down = False
        await clock.run_until(day + 24 * MIN)
        first = new_alerts(await box.events())
        assert len(first) == 1
        await box.stop(crash=True)
        box.lose_sqlite()
        await box.start()
        await clock.run_until(day + 40 * MIN)
        assert new_alerts(await box.events()) == first
        assert len(await remote_on(fake).alerts()) == 1
    finally:
        await box.stop()


async def test_r9_5_copies_of_one_alert_are_joined_and_a_remade_id_is_not() -> None:
    """Two copies of one group alert with the same ``updated_at``: the hot store keeps the
    members and dated joins of both, in either order. A row with the same id and another
    creation time is another alert (fix round 8) and gives it nothing."""
    made = NOW - timedelta(minutes=5)
    lead = "member joined NVDA arm=0 at=" + made.isoformat()
    peer = "member joined AAPL arm=2 at=" + made.isoformat()
    first = alert(1, created_at=made, updated_at=made, members=["NVDA"], gate_trace=[lead])
    full = first.model_copy(
        update={
            "tickers": ["NVDA", "AAPL"],
            "members": ["NVDA", "AAPL"],
            "gate_trace": [lead, peer],
        }
    )
    for order in ([first, full], [full, first]):
        hot = InMemoryStore()
        for copy in order:
            await hot.restore_alert(copy)
        row = hot.alert_by_id(first.id)
        assert row is not None
        assert row.tickers == ["NVDA", "AAPL"] and row.members == ["NVDA", "AAPL"]
        assert row.gate_trace == [lead, peer]
    hot = InMemoryStore()
    await hot.restore_alert(full)
    again = first.model_copy(update={"created_at": made + SEC, "updated_at": made + SEC})
    await hot.restore_alert(again)
    row = hot.alert_by_id(first.id)
    assert row is not None and row.members == ["NVDA"] and row.gate_trace == [lead]
