"""Fix round 10 (PR #25 review of 68e7717): the reviewer's sequences, through
``Engine.start()`` with the real ``DurableStore`` and the one shared ``local.sqlite3``."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.engine import pipeline as pipeline_mod
from newsengine.scoring import gates as gates_mod
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket
from tests.unit.engine.test_outage_invariants import Watch, held
from tests.unit.engine.test_outage_merge import DAYS, new_alerts
from tests.unit.engine.test_outage_restart import MIN, Box
from tests.unit.engine.test_outage_round8 import GROUP
from tests.unit.store.test_durable import remote_on


async def legacy_group(
    tmp_path: Path, day: datetime, monkeypatch: pytest.MonkeyPatch
) -> tuple[Box, FakeMongo, FakeClock, FakeMarket]:
    """A market-wide row as an earlier version wrote it (no ``member joined`` line), made
    in the first five minutes; the engine is stopped and this version takes over."""
    clock = FakeClock(day)
    fake = FakeMongo()
    market = FakeMarket(clock)
    for sym in GROUP:
        market.set_move(sym, day, 4.5)
    box = Box(tmp_path, fake, clock, market)
    with monkeypatch.context() as earlier:
        earlier.setattr(gates_mod, "_joined", lambda *_: "market_wide:member")
        await box.start()
        await clock.run_until(day + 5 * MIN)
        [first] = new_alerts(await box.events())
        assert first.payload["kind"] == "market_wide"
        await box.stop()
    return box, fake, clock, market


def state_of(box: Box) -> dict[str, Any]:
    """Every counter, delivered step and hold the gates have."""
    g = box.eng.gates
    return {
        "arms": {tk: lad.arm for tk, lad in sorted(g.ladders.items())},
        "fired": {tk: sorted(lad.fired) for tk, lad in sorted(g.ladders.items()) if lad.fired},
        "holds": {tk: dict(dirs) for tk, dirs in sorted(g.standing.items())},
        # of tickers with a delivered step; a flat ticker's date moves with every quote
        "resets": {tk: at for tk, at in sorted(g.resets.items()) if g.ladders[tk].fired},
    }


@pytest.mark.parametrize("day", DAYS[1:])
@pytest.mark.parametrize("snapshot", [True, False])
async def test_r10_1_member_reset_survives_a_late_join_and_a_restart(
    tmp_path: Path, day: datetime, snapshot: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NVDA, a member of a group row from an earlier version, resets. GOOGL then joins
    the group, which changes the row after the reset. After a clean restart NVDA's reset
    is still known: its next 4% crossing alerts, on the next counter. The same when the
    snapshot is lost and only the stored row and the reset record are left."""
    box, fake, clock, market = await legacy_group(tmp_path, day, monkeypatch)
    market.set_move("NVDA", day + 6 * MIN, 0.0)
    market.set_move("NVDA", day + 8 * MIN, 3.5)
    market.set_move("GOOGL", day + 9 * MIN, 4.5)
    await box.start()
    try:
        await clock.run_until(day + 17 * MIN)
        lad = box.eng.gates.ladders["NVDA"]
        assert lad.arm == 1 and sorted(lad.fired) == [(4, "up", 0)]
        [row] = [a for a in await remote_on(fake).alerts() if a.members]
        assert row.members == [*GROUP, "GOOGL"]
        await box.stop()
        if not snapshot:
            (box.state / SNAPSHOT_FILE).unlink()
        await box.start()
        market.set_move("NVDA", day + 24 * MIN, 4.5)
        await clock.run_until(day + 34 * MIN)
        pushes = new_alerts(await box.events())
        assert [p.payload["kind"] for p in pushes] == ["market_wide", "price_only"]
        assert pushes[1].payload["tickers"] == ["NVDA"] and pushes[1].payload["arm"] == 1
        stored = [a.id for a in await remote_on(fake).alerts() if a.ladder_level != 0]
        assert sorted(stored) == sorted(p.payload["id"] for p in pushes)
        assert box.store.outbox_depth() == 0
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
@pytest.mark.parametrize("snapshot", [True, False])
async def test_r10_3_restarts_without_new_quotes_change_nothing(
    tmp_path: Path, day: datetime, snapshot: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One reset counts once. NVDA of a group row from an earlier version resets and
    stays at +3.5%. Four restarts later (with or without the snapshot) every counter,
    delivered step, hold and reset date is what it was, and the next crossing alerts on
    counter 1."""
    box, _fake, clock, market = await legacy_group(tmp_path, day, monkeypatch)
    market.set_move("NVDA", day + 6 * MIN, 0.0)
    market.set_move("NVDA", day + 8 * MIN, 3.5)
    await box.start()
    try:
        await clock.run_until(day + 17 * MIN)
        before = state_of(box)
        assert before["arms"]["NVDA"] == 1
        for minute in (17, 19, 21, 23):
            await clock.run_until(day + minute * MIN)
            await box.stop()
            if not snapshot:
                (box.state / SNAPSHOT_FILE).unlink()
            await box.start()
            await clock.run_until(day + (minute + 1) * MIN)
            assert state_of(box) == before, f"restart at minute {minute}"
        market.set_move("NVDA", day + 24 * MIN, 4.5)
        await clock.run_until(day + 34 * MIN)
        pushes = new_alerts(await box.events())
        assert [p.payload["kind"] for p in pushes] == ["market_wide", "price_only"]
        assert pushes[1].payload["arm"] == 1
    finally:
        await box.stop()


async def held_at_four(tmp_path: Path, day: datetime) -> tuple[Box, FakeMongo, FakeClock, Any]:
    """Empty state, Mongo down, NVDA at +4.5% on the first quote: held at the 4% step."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 4.5)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    await clock.run_until(day + 4 * MIN)
    assert await held(box) == {"NVDA": 4}
    return box, fake, clock, market


@pytest.mark.parametrize("day", DAYS[1:])
@pytest.mark.parametrize("known", ["mongo", "sqlite"])
@pytest.mark.parametrize("move", [7.5, -7.5])
async def test_r10_2_known_history_lets_a_further_step_alert(
    tmp_path: Path, day: datetime, known: str, move: float
) -> None:
    """The 4% step is held with unknown history. Mongo then answers without a row, so
    history is known (``mongo``), also after a second outage and a restart, where the
    SQLite file vouches (``sqlite``). No source has the 7% step as delivered: a live
    crossing of it, on either side, alerts once. The 4% hold itself stays [D-24]."""
    box, fake, clock, market = await held_at_four(tmp_path, day)
    watch = Watch(box, fake)
    try:
        fake.down = False
        await clock.run_until(day + 7 * MIN)
        assert await box.store.ping()
        assert await held(box) == {"NVDA": 4}
        if known == "sqlite":
            fake.down = True
            await box.stop()
            await box.start()
            await clock.run_until(day + 9 * MIN)
            assert await held(box) == {"NVDA": 4}
        market.set_move("NVDA", day + 10 * MIN, move)
        await clock.run_until(day + 14 * MIN)
        [push] = await watch.check()
        assert push.payload["ladder_level"] == 7
        fake.down = False
        await clock.run_until(day + 20 * MIN)
        assert await watch.settled() == [push]
        assert [a.id for a in await remote_on(fake).alerts()] == [push.payload["id"]]
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
@pytest.mark.parametrize("hold", [True, False])
async def test_r10_2_unknown_history_further_step_is_the_one_named_branch(
    tmp_path: Path, day: datetime, hold: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case left to the owner: Mongo never answers, so history stays unknown, and
    the held move goes on through the 7% step. As decided for now it is held and shown
    (``hold``). The other side of the one branch, ready for the owner's answer: the step
    alerts under its own id and is stored next to nothing else."""
    monkeypatch.setattr(pipeline_mod, "HOLD_FURTHER_STEPS_WHILE_UNKNOWN", hold)
    box, fake, clock, market = await held_at_four(tmp_path, day)
    watch = Watch(box, fake)
    try:
        market.set_move("NVDA", day + 10 * MIN, 7.5)
        await clock.run_until(day + 14 * MIN)
        pushes = await watch.check()
        if hold:
            assert pushes == [] and await held(box) == {"NVDA": 7}
        else:
            assert [p.payload["ladder_level"] for p in pushes] == [7]
            assert await held(box) == {"NVDA": 4}
        fake.down = False
        await clock.run_until(day + 20 * MIN)
        assert await watch.settled() == pushes
        assert len(await remote_on(fake).alerts()) == len(pushes)
    finally:
        await box.stop()
