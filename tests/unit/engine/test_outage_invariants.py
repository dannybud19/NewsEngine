"""Fix round 6 (PR #25 review of 20db15b): the four rules every start, outage, restart
and recovery must keep, each checked as a property over the matrix through
``Engine.start()`` with the real ``DurableStore`` and the one shared ``local.sqlite3``.

(i)   An alert id that any surviving local source or Mongo knows as delivered is never
      pushed again, and such an alert missing from Mongo is queued for it.
(ii)  A Mongo alert row is never overwritten with a different alert.
(iii) Only a live dated quote can re-arm a fired step: a snapshot or stale price cannot.
(iv)  Unknown history means held until a live reset, even after Mongo returns [D-24].

Fix round 7 (review of dad06f5) adds the rules of the one merge of all sources:

(v)    Joining sources never lowers or drops a hold: it is the highest any source has.
(vi)   A hold ends only on a live dated quote under the re-arm level, as a fired step
       does. A change of sign without such a quote ends nothing.
(vii)  History is known when one surviving source vouches for it: a step above every
       delivered one then alerts as usual. A missing snapshot alone changes nothing.
(viii) An alert that Mongo does not have yet is never evicted or trimmed away.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.models import Alert
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.prices import et
from tests.fakes.scenarios import make_rig, price_path
from tests.unit.engine.test_outage_merge import DAYS, HOW_NAMES, new_alerts, restart, spread
from tests.unit.engine.test_outage_restart import MIN, Box, mongo_with_nvda_alert
from tests.unit.engine.test_outage_sqlite_lost import PatchyMarket, market_at
from tests.unit.store.test_durable import remote_on

MOVE = 7.5  # past the 7% step: always an interrupt, so each push is one "alert" event


class Watch:
    """Follows one machine and checks rules (i) and (ii) at every look."""

    def __init__(self, box: Box, fake: FakeMongo, delivered: list[Alert] | None = None) -> None:
        self.box, self.fake = box, fake
        self.rows: dict[str, Alert] = {a.id: a for a in delivered or []}
        self.known = set(self.rows)  # delivered before this machine's first start

    async def check(self) -> list[Any]:
        pushes = new_alerts(await self.box.events())
        ids = [p.payload["id"] for p in pushes]
        assert len(ids) == len(set(ids)), f"an alert id was pushed twice: {ids}"
        assert not self.known & set(ids), "an id Mongo already held was pushed again"
        if not self.fake.down:
            for a in await remote_on(self.fake).alerts():
                old = self.rows.setdefault(a.id, a)
                new = a.model_dump()
                changed = {k: (v, new[k]) for k, v in old.model_dump().items() if new[k] != v}
                if changed.get("seq", (0,))[0] is None:
                    # The same alert's own second write: its place in the event stream,
                    # set once at publication. It may still be in the outbox at a look.
                    self.rows[a.id] = old.model_copy(update={"seq": new["seq"]})
                    del changed["seq"]
                assert not changed, f"Mongo row {a.id} was rewritten: {changed}"
            assert set(self.rows) <= {a.id for a in await remote_on(self.fake).alerts()}
        return pushes

    async def settled(self) -> list[Any]:
        """Mongo is back and drained: everything pushed is stored there, once."""
        store = self.box.store
        assert await store.ping() and store.outbox_depth() == store.dead == 0
        return await self.check()


def flat_then(clock: FakeClock, day: datetime, move: float = MOVE) -> PatchyMarket:
    market = PatchyMarket(clock)
    market.set_move("NVDA", day, 0.0)
    market.set_move("NVDA", day + 4 * MIN, move)
    return market


# --------------------------------------------- (iii) only a live dated quote can re-arm
SNAPSHOTS = ["stale", "current", "lost"]


@pytest.mark.parametrize(
    ("day", "snapshot", "nvda_fails", "mongo_up_first"),
    spread(
        DAYS[1:],
        SNAPSHOTS,
        [True, False],
        [True, False],
        fast=1,
        keep={(DAYS[2], "stale", True, True)},
    ),
)
async def test_only_a_live_dated_quote_can_rearm(
    tmp_path: Path, day: datetime, snapshot: str, nvda_fails: bool, mongo_up_first: bool
) -> None:
    """Reviewer probe 1. SQLite is intact and knows the +7.5% alert. The engine restarts
    in an outage on a snapshot saved while NVDA was still at 0% (or the current one, or
    none), and NVDA's quote fails for two minutes. The old 0% is not a reset."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = not mongo_up_first
    market = flat_then(clock, day)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 3 * MIN)
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "minute3.json")
        await clock.run_until(day + 8 * MIN)
        [push] = await watch.check()
        await box.stop(crash=snapshot == "lost")
        if snapshot == "stale":
            shutil.copy(tmp_path / "minute3.json", box.state / SNAPSHOT_FILE)
        fake.down = True
        if nvda_fails:
            market.nvda_back = day + 10 * MIN
        await box.start()
        await clock.run_until(day + 16 * MIN)
        assert await watch.check() == [push]
        fake.down = False
        await clock.run_until(day + 20 * MIN)
        assert await watch.settled() == [push]
        assert [a.id for a in await remote_on(fake).alerts()] == [push.payload["id"]]
        # a live quote under the re-arm level is a reset: the next crossing alerts again
        market.set_move("NVDA", day + 20 * MIN, 0.0)
        market.set_move("NVDA", day + 23 * MIN, MOVE)
        await clock.run_until(day + 27 * MIN)
        assert len(await watch.settled()) == 2
    finally:
        await box.stop()


# ------------------------------ (i) a delivered id is never pushed again, and is stored
@pytest.mark.parametrize(
    ("day", "how"),
    spread(DAYS[1:], HOW_NAMES[1:], fast=1, keep={(DAYS[2], "wipe"), (DAYS[1], "crash_wipe")}),
)
async def test_alert_known_to_a_surviving_source_reaches_mongo_once(
    tmp_path: Path, day: datetime, how: str
) -> None:
    """Reviewer probes 2 and 3. Empty state, Mongo down, one +7.5% push, then a restart
    that keeps or loses the snapshot and the shared SQLite file. While any local source
    still knows the alert it is queued for Mongo and never repeated, here or after a
    later start from clean state. With both files gone the move stays held [D-24]."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    box = Box(tmp_path, fake, clock, flat_then(clock, day))
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 8 * MIN)
        [push] = await watch.check()
        await restart(box, how)
        await clock.run_until(day + 11 * MIN)
        fake.down = False
        await clock.run_until(day + 18 * MIN)
        assert await watch.settled() == [push]
        stored = [a.id for a in await remote_on(fake).alerts()]
        if how == "crash_wipe":  # nothing local survived: unknowable, so held, not repeated
            assert stored == []
            assert (await box.eng.health())["held_moves"] == {"NVDA": 7}
        else:
            assert stored == [push.payload["id"]]
            assert (await box.eng.health())["held_moves"] == {}
            await restart(box, "crash_wipe")  # Mongo alone now knows the alert
        await clock.run_until(day + 24 * MIN)
        assert await watch.settled() == [push]
    finally:
        await box.stop()


# -------------------------------------- (ii) a Mongo row is never replaced by another
@pytest.mark.parametrize(
    ("day", "how", "recover_min", "recross"),
    spread(DAYS[1:], HOW_NAMES, [9, 13, 17], [False, True], fast=2),
)
async def test_mongo_rows_are_never_rewritten(
    tmp_path: Path, day: datetime, how: str, recover_min: int, recross: bool
) -> None:
    """Mongo holds an earlier NVDA alert and local state is empty. The move stands, or
    resets and crosses again; the engine restarts mid-outage in every mode and Mongo
    returns before, around or after the new alert. The earlier row is byte for byte the
    same at every look, and a real new crossing lands in a row of its own."""
    clock = FakeClock(day)
    fake, prior = await mongo_with_nvda_alert(clock, market_at(clock, day, MOVE))
    fake.down = True
    start = clock.now()
    market = market_at(clock, day, MOVE)
    if recross:
        market.set_move("NVDA", start + 5 * MIN, 0.0)
        market.set_move("NVDA", start + 10 * MIN, MOVE + 0.1)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake, [prior])
    await box.start()
    try:
        for minute in (8, recover_min, 20):
            if minute == 8:
                await clock.run_until(start + 8 * MIN)
                await restart(box, how)
            else:
                await clock.run_until(start + minute * MIN)
                fake.down = False
            await watch.check()
        pushes = await watch.settled()
        assert len(pushes) == int(recross)
        assert len(await remote_on(fake).alerts()) == 1 + int(recross)
        await restart(box, "crash")
        await clock.run_until(clock.now() + 4 * MIN)
        assert await watch.settled() == pushes
    finally:
        await box.stop()


# ------------------------------- (iv) unknown history: held until a live reset [D-24]
@pytest.mark.parametrize(
    ("day", "how", "pushed_before", "direction"),
    spread(DAYS[1:], ["none", "stop", "crash"], [True, False], [1, -1], fast=2),
)
async def test_unknown_history_is_held_until_a_live_reset(
    tmp_path: Path, day: datetime, how: str, pushed_before: bool, direction: int
) -> None:
    """The engine starts with no local history and Mongo unreachable, on a standing move
    (which an earlier run, whose files are gone, may or may not have pushed). Mongo
    returns with no row for it: the hold stays, through restarts, visible in /health,
    until a live quote under the re-arm level. Then a new crossing alerts once."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    move = MOVE * direction
    market = flat_then(clock, day, move) if pushed_before else market_at(clock, day, move)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    earlier: list[Any] = []
    try:
        await clock.run_until(day + 8 * MIN)
        if pushed_before:
            earlier = await watch.check()
            assert len(earlier) == 1
            await restart(box, "crash_wipe")
            await clock.run_until(day + 10 * MIN)
        held = {"NVDA": 7 * direction}
        assert (await box.eng.health())["held_moves"] == held
        fake.down = False
        await clock.run_until(day + 14 * MIN)
        assert (await box.eng.health())["held_moves"] == held
        await restart(box, how)
        await clock.run_until(day + 18 * MIN)
        assert await watch.settled() == earlier
        assert (await box.eng.health())["held_moves"] == held
        assert await remote_on(fake).alerts() == []
        market.set_move("NVDA", day + 18 * MIN, 0.0)  # the live reset
        await clock.run_until(day + 20 * MIN)
        assert (await box.eng.health())["held_moves"] == {}
        market.set_move("NVDA", day + 20 * MIN, move)
        await clock.run_until(day + 25 * MIN)
        [fresh] = (await watch.settled())[len(earlier) :]
        assert [a.id for a in await remote_on(fake).alerts()] == [fresh.payload["id"]]
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_recovery_that_finds_the_row_ends_the_hold(tmp_path: Path, day: datetime) -> None:
    """The other half of D-24: when Mongo returns WITH the row, the hold is answered and
    the stored alert takes over. Nothing is pushed and nothing stays held."""
    clock = FakeClock(day)
    fake, prior = await mongo_with_nvda_alert(clock, market_at(clock, day, MOVE))
    fake.down = True
    box = Box(tmp_path, fake, clock, market_at(clock, day, MOVE))
    watch = Watch(box, fake, [prior])
    await box.start()
    try:
        await clock.run_until(clock.now() + 4 * MIN)
        assert (await box.eng.health())["held_moves"] == {"NVDA": 7}
        fake.down = False
        await clock.run_until(clock.now() + 5 * MIN)
        assert await watch.settled() == []
        assert (await box.eng.health())["held_moves"] == {}
    finally:
        await box.stop()


# ------------------------------------------ the real write path, with the real fsync
@pytest.mark.real_fsync
async def test_real_snapshot_and_sqlite_writes_survive_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The suite stubs the snapshot fsync for speed. This case keeps it: the snapshot is
    flushed and replaced on disk, the outbox row sits in the SQLite file, and a new
    process image (fresh connections) reads both back and neither repeats nor loses."""
    flushed: list[int] = []
    real = os.fsync

    def counting(fd: int) -> None:
        real(fd)
        flushed.append(fd)

    monkeypatch.setattr(os, "fsync", counting)
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    box = Box(tmp_path, fake, clock, flat_then(clock, day))
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 8 * MIN)
        [push] = await watch.check()
        await box.stop()
        assert flushed and (box.state / SNAPSHOT_FILE).stat().st_size > 0
        with sqlite3.connect(box.sqlite) as raw:  # a second, independent reader
            ops = [op for (op,) in raw.execute("SELECT op FROM outbox")]
        assert "add_alert" in ops
        before = len(flushed)
        await box.start()
        fake.down = False
        await clock.run_until(day + 13 * MIN)
        assert await watch.settled() == [push] and len(flushed) > before
        assert [a.id for a in await remote_on(fake).alerts()] == [push.payload["id"]]
    finally:
        await box.stop()


# =========================================================================== round 7
# What is lost at a restart: nothing, the snapshot, the shared SQLite file, or both.
LOSSES = HOW_NAMES[1:]  # stop, crash, wipe, crash_wipe
NOTHING_LEFT = "crash_wipe"


async def held(box: Box) -> dict[str, Any]:
    return dict((await box.eng.health())["held_moves"])


def up_hold(moves: dict[str, Any]) -> int:
    """The held upward step of NVDA in ``/health`` (one level, or one per direction)."""
    got = moves.get("NVDA", 0)
    return max([0, *(got if isinstance(got, list) else [got])])


def test_joining_sources_only_raises_a_hold_and_only_a_later_reset_ends_it() -> None:
    """Rules (v) and (vi) on the one function, without an engine."""
    gates = make_rig().gates
    t = DAYS[1]
    day = gates.calendar.session_day(t)
    gates.merge_history(day, holds=[("NVDA", "up", 7, t + MIN)])
    gates.merge_history(day, holds=[("NVDA", "up", 4, t), ("NVDA", "down", 4, t)])
    assert gates.standing_level("NVDA", "up") == 7 and gates.standing_level("NVDA", "down") == 4
    gates.merge_history(day)  # a source that knows nothing takes nothing away
    assert gates.standing_level("NVDA", "up") == 7
    assert not gates.apply_reset("NVDA", None)  # an undated price ends nothing
    assert gates.standing_level("NVDA", "down") == 4
    gates.apply_reset("NVDA", t + MIN / 2)  # dated after one hold, before the other
    assert gates.standing_level("NVDA", "up") == 7 and gates.standing_level("NVDA", "down") == 0
    gates.apply_reset("NVDA", t + 2 * MIN)
    assert gates.standing == {}
    gates.merge_history(day, holds=[("NVDA", "up", 7, t + MIN)])  # a stale copy of it
    assert gates.standing == {}


def test_normal_running_does_not_reset_on_a_change_of_sign() -> None:
    """The rule on main that (vi) copies: +7.5% to -3.5% and back, with no quote under
    3%, is one alert. Only the quote under 3% re-arms."""
    t = et(2026, 12, 17, 10, 0)
    rig = make_rig()
    price_path(rig, "NVDA", t, [7.5, 7.5, 7.5, -3.5, -3.5, 7.5, 7.5, 7.5])
    assert len(rig.pushes()) == 1
    price_path(rig, "NVDA", t + 70 * MIN, [2.9, 7.5, 7.5, 7.5])
    assert len(rig.pushes()) == 2
