"""Fix round 4 (PR #25 review of 597fd81): recovery and degraded startup merge three
sources of gate history (Mongo, the SQLite alert cache and snapshot, the live gates).

Two rules, tested as a matrix through ``Engine.start()`` with the real ``DurableStore``:
a reset or alert the engine saw itself is never undone by stored history arriving later,
and a step that local evidence proves fired stays fired until a real reset.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from tests.fakes.market import FakeMarket
from tests.unit.engine.test_outage_merge import HOW_NAMES, KEPT, new_alerts, restart, spread
from tests.unit.engine.test_outage_restart import MIN, Box
from tests.unit.store.test_durable import NOW, remote_on

# ------------------------------------------------- finding 1: an observed reset survives


async def seven_percent_run(tmp_path: Path, clock: FakeClock) -> tuple[Box, Any]:
    """A healthy run alerts on NVDA +7.5% and runs five minutes."""
    market = FakeMarket(clock)
    market.set_move("NVDA", NOW, 7.5)
    box = Box(tmp_path, FakeMongo_(), clock, market)
    await box.start()
    await clock.run_until(clock.now() + 5 * MIN)
    [first] = new_alerts(await box.events())
    assert first.payload["ladder_level"] == 7 and first.payload["arm"] == 0
    return box, first


def FakeMongo_() -> Any:
    from tests.fakes.fake_mongo import FakeMongo

    return FakeMongo()


def lose(box: Box, *, snapshot: bool, sqlite: bool) -> None:
    if snapshot:
        box.lose_snapshot()
    if sqlite:
        box.lose_sqlite()


@pytest.mark.parametrize(
    ("snapshot", "sqlite", "how", "recover_min"),
    spread(KEPT, HOW_NAMES, [8, 12, 30], fast=6, keep={(True, False, "none", 30)}),
)
async def test_locally_known_step_stays_fired_without_a_reset(
    tmp_path: Path, snapshot: bool, sqlite: bool, how: str, recover_min: int
) -> None:
    """NVDA alerted at +7.5%. The engine stops and Mongo goes down. Whatever local
    evidence survives (snapshot, SQLite alert cache or both), a dip to +3.5% (above the
    re-arm level) and a return to +7.5% is the same move: no second alert, before or
    after Mongo returns, however often the engine restarts [O-41, O-51]."""
    clock = FakeClock(NOW)
    box, first = await seven_percent_run(tmp_path, clock)
    await box.stop()
    lose(box, snapshot=not snapshot, sqlite=not sqlite)
    box.fake.down = True
    start = clock.now()
    box.market.set_move("NVDA", start, 3.5)
    box.market.set_move("NVDA", start + 11 * MIN, 7.5)
    await box.start()
    try:
        for at in sorted({recover_min, 14}):
            await clock.run_until(start + at * MIN)
            # The known step is in force on whatever arm the ticker is on now, also on
            # one raised for unknown history: the hold of the same level is not what
            # keeps it quiet (fix round 9).
            if at <= 14:  # before the restart in this run, which may lose everything
                lad = box.eng.gates.ladders["NVDA"]
                assert (7, "up", lad.arm) in lad.fired
            if at == recover_min:
                box.fake.down = False
            if at == 14:
                await restart(box, how)
        await clock.run_until(start + 35 * MIN)
        assert new_alerts(await box.events()) == [first]
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert [a.id for a in await remote_on(box.fake).alerts()] == [first.payload["id"]]
    finally:
        await box.stop()


async def test_reviewer_probe_cached_seven_percent_alert(tmp_path: Path) -> None:
    """The reviewer's exact sequence: crash (SQLite kept, snapshot lost), degraded start at
    +3.5%, back to +7.5% at minute 11. The cached step keeps its arm and stays fired."""
    clock = FakeClock(NOW)
    box, first = await seven_percent_run(tmp_path, clock)
    await box.stop(crash=True)
    box.fake.down = True
    start = clock.now()
    box.market.set_move("NVDA", start, 3.5)
    box.market.set_move("NVDA", start + 11 * MIN, 7.5)
    await box.start()
    try:
        await clock.run_until(start + 20 * MIN)
        lad = box.eng.gates.ladders["NVDA"]
        assert lad.arm == 0 and (7, "up", 0) in lad.fired
        # Round 7: this file has seen Mongo history, so the history is known and no raised
        # counter is in use (until then the test expected one waiting here). Round 8: a
        # raised counter no longer waits anywhere, so ``arm == 0`` above says it all.
        assert "NVDA" not in box.eng._unreconciled
        assert new_alerts(await box.events()) == [first]
    finally:
        await box.stop()
