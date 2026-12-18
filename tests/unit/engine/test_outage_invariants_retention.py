"""Rules (vii) and (viii) of ``test_outage_invariants.py`` (fix round 7, PR #25 review
of dad06f5), and the saved reset that rules (v) and (vi) rely on. A file of its own only
so that the test workers can run it beside the other invariants."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import pytest

from newsengine.clock import FakeClock
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.fakes.fake_mongo import FakeMongo
from tests.unit.engine.test_outage_invariants import (
    LOSSES,
    MOVE,
    NOTHING_LEFT,
    Watch,
    flat_then,
    held,
)
from tests.unit.engine.test_outage_merge import DAYS, HOW_NAMES, restart, spread
from tests.unit.engine.test_outage_restart import MIN, Box
from tests.unit.engine.test_outage_sqlite_lost import market_at
from tests.unit.store.test_durable import remote_on

FRIDAY = datetime(2026, 3, 13, 14, 0, tzinfo=DAYS[0].tzinfo)


@pytest.mark.parametrize(
    ("hours", "first", "second"),
    spread(
        [75, 70, 100],
        HOW_NAMES,
        LOSSES,
        fast=3,
        keep={(75, "none", "wipe"), (75, "wipe", "crash")},
    ),
)
async def test_an_alert_mongo_lacks_outlives_the_retention_window(
    tmp_path: Path, hours: int, first: str, second: str
) -> None:
    """Rule (viii), reviewer finding 4. A Friday outage push, a restart that loses
    ``first`` with Mongo still down, then a restart losing ``second`` after a gap on
    either side of the 72 hour window (plus slack), with Mongo back. While one local
    source survives each restart, the alert is written to Mongo before anything is
    evicted or trimmed, and it is never pushed again."""
    clock = FakeClock(FRIDAY)
    fake = FakeMongo()
    fake.down = True
    market = flat_then(clock, FRIDAY)
    market.set_move("NVDA", FRIDAY + 8 * MIN, 0.0)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(FRIDAY + 8 * MIN)
        [push] = await watch.check()
        await restart(box, first)
        await clock.run_until(FRIDAY + 12 * MIN)
        await box.stop(crash=second.startswith("crash"))
        if second.endswith("wipe"):
            box.lose_sqlite()
        clock.advance(hours * 3600)
        fake.down = False
        await box.start()
        await clock.run_until(clock.now() + 8 * MIN)
        assert await watch.settled() == [push]
        kept = NOTHING_LEFT not in (first, second)
        assert [a.id for a in await remote_on(fake).alerts()] == [push.payload["id"]] * kept
        await clock.run_until(clock.now() + 20 * MIN)  # past the next eviction pass
        await restart(box, NOTHING_LEFT)
        await clock.run_until(clock.now() + 4 * MIN)
        assert await watch.settled() == [push]
        assert [a.id for a in await remote_on(fake).alerts()] == [push.payload["id"]] * kept
    finally:
        await box.stop()


@pytest.mark.parametrize(
    ("day", "first", "second"),
    spread(DAYS[1:], LOSSES, HOW_NAMES, fast=3, keep={(DAYS[1], "crash", "none")}),
)
async def test_a_higher_step_alerts_when_one_source_knows_the_history(
    tmp_path: Path, day: datetime, first: str, second: str
) -> None:
    """Rule (vii), reviewer finding 3. A healthy run stores the 4% alert, Mongo goes down
    and the engine restarts losing ``first``. NVDA rises to +7.5%. With the SQLite file
    kept, history is known whatever became of the snapshot: the 7% step alerts once and
    is stored on recovery. With the file gone it is unknown: at most one new alert, never
    a repeat. A second restart and the reset never add or rewrite anything."""
    clock = FakeClock(day)
    fake = FakeMongo()
    market = market_at(clock, day, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 5 * MIN)
        assert len(await watch.settled()) == 1
        fake.down = True
        market.set_move("NVDA", day + 6 * MIN, MOVE)
        market.set_move("NVDA", day + 13 * MIN, 0.0)
        await restart(box, first)
        await clock.run_until(day + 10 * MIN)
        vouched = first in ("stop", "crash")
        pushes = (await watch.check())[1:]
        assert len(pushes) == 1 if vouched else len(pushes) <= 1
        assert not vouched or await held(box) == {}
        await restart(box, second)
        await clock.run_until(day + 15 * MIN)
        fake.down = False
        await clock.run_until(day + 20 * MIN)
        assert (await watch.settled())[1:] == pushes
        levels = sorted(a.ladder_level for a in await remote_on(fake).alerts())
        if vouched and second != NOTHING_LEFT:
            assert levels == [4, 7]
        assert levels[0] == 4 and len(levels) <= 2 and await held(box) == {}
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
@pytest.mark.parametrize("mongo_up", [True, False])
async def test_a_reset_the_sqlite_file_saw_outlives_a_stale_snapshot(
    tmp_path: Path, day: datetime, mongo_up: bool
) -> None:
    """The other side of rule (v): the snapshot's copy of a hold is joined, but a reset
    seen later is saved in SQLite and still ends it. A snapshot from before the reset
    comes back at a restart: the hold stays ended and the next crossing alerts."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = market_at(clock, day, MOVE)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 4 * MIN)
        assert await held(box) == {"NVDA": 7}
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "held.json")
        market.set_move("NVDA", day + 4 * MIN, 0.0)
        await clock.run_until(day + 7 * MIN)
        assert await held(box) == {}
        await box.stop(crash=True)
        shutil.copy(tmp_path / "held.json", box.state / SNAPSHOT_FILE)
        fake.down = not mongo_up
        await box.start()
        market.set_move("NVDA", day + 8 * MIN, MOVE)
        await clock.run_until(day + 14 * MIN)
        assert await held(box) == {}
        fake.down = False
        await clock.run_until(day + 18 * MIN)
        [fresh] = await watch.settled()
        assert [a.id for a in await remote_on(fake).alerts()] == [fresh.payload["id"]]
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_a_reset_survives_the_loss_of_the_arm_record(tmp_path: Path, day: datetime) -> None:
    """Rule (vi) across a restart. Alert, live reset, then Mongo goes down and the engine
    crashes: the snapshot and its arm record are gone, SQLite keeps the alert and the
    date of the reset. The move is back over 4% on the first quote: a new crossing."""
    clock = FakeClock(day)
    fake = FakeMongo()
    market = market_at(clock, day, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 5 * MIN)
        market.set_move("NVDA", day + 5 * MIN, 0.0)
        await clock.run_until(day + 8 * MIN)
        [first] = await watch.settled()
        fake.down = True
        market.set_move("NVDA", day + 8 * MIN, 4.6)
        await restart(box, "crash")
        await clock.run_until(day + 14 * MIN)
        [first_again, fresh] = await watch.check()
        assert first_again == first and fresh.payload["id"] != first.payload["id"]
        fake.down = False
        await clock.run_until(day + 18 * MIN)
        assert len(await watch.settled()) == 2 and len(await remote_on(fake).alerts()) == 2
    finally:
        await box.stop()
