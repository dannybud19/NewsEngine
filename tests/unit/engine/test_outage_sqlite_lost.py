"""Fix round 5 (PR #25 review of 9850145): serve mode keeps the outbox, the event log, the
alert cache and the engine's hold and reset records in ONE ``local.sqlite3``. When that
file is lost between two degraded starts, nothing local can vouch for what was sent.

One rule, tested through ``Engine.start()`` with the real ``DurableStore``: a SQLite file
that has neither seen Mongo history nor carries this outage's records makes every ticker's
history unknown, whatever the snapshot says. A standing move is held [D-24], a new crossing
gets its own id, and no Mongo row is ever rewritten.
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from newsengine.clock import FakeClock
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket
from tests.unit.engine.test_outage_merge import DAYS, SLOW, new_alerts, restart, spread
from tests.unit.engine.test_outage_restart import MIN, Box, mongo_with_nvda_alert
from tests.unit.store.test_durable import remote_on

# The snapshot survives (the reviewer's case) or is lost with the SQLite file, on the
# default day and in both DST mismatch weeks. Fast: ``wipe`` in both of those weeks (the
# reviewer's probes) and one ``crash_wipe``; ``make check-all`` runs all six.
LOSSES = [
    pytest.param(day, how, id=f"{name}-{how}", marks=marks)
    for how in ("wipe", "crash_wipe")
    for day, name, marks in zip(
        DAYS,
        ["december_17", "march_16", "october_28"],
        [[SLOW], [], []] if how == "wipe" else [[], [SLOW], [SLOW]],
        strict=True,
    )
]


def market_at(clock: FakeClock, day: datetime, move: float) -> FakeMarket:
    market = FakeMarket(clock)
    market.set_move("NVDA", day, move)
    return market


@pytest.mark.parametrize(("day", "how"), LOSSES)
@pytest.mark.parametrize("move", [-4.5, pytest.param(4.5, marks=SLOW)])
async def test_standing_move_is_never_pushed_again_after_sqlite_is_lost(
    tmp_path: Path, day: datetime, how: str, move: float
) -> None:
    """Reviewer probe 1: Mongo holds the NVDA alert, the first degraded start holds the
    standing move, then the shared SQLite file vanishes and the engine restarts."""
    clock = FakeClock(day)
    fake, prior = await mongo_with_nvda_alert(clock, market_at(clock, day, move))
    fake.down = True
    start = clock.now()
    box = Box(tmp_path, fake, clock, market_at(clock, day, move))
    await box.start()
    try:
        await clock.run_until(start + 8 * MIN)
        step = 4 if move > 0 else -4
        assert (await box.eng.health())["held_moves"] == {"NVDA": step}
        await restart(box, how)
        await clock.run_until(start + 605 * MIN / 60)
        assert (await box.eng.health())["held_moves"] == {"NVDA": step}
        fake.down = False
        await clock.run_until(start + 20 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert await box.events() == []
        assert await remote_on(fake).alerts() == [prior]  # same row, not rewritten
        # history is known from here on: one more loss-free restart stays silent too
        await restart(box, "crash")
        await clock.run_until(clock.now() + 5 * MIN)
        assert await box.events() == []
        assert await remote_on(fake).alerts() == [prior]
    finally:
        await box.stop()


@pytest.mark.parametrize(("day", "how"), LOSSES)
@pytest.mark.parametrize("recover_s", [605, pytest.param(840, marks=SLOW)])
async def test_fresh_crossing_after_sqlite_is_lost_gets_its_own_id(
    tmp_path: Path, day: datetime, how: str, recover_s: int
) -> None:
    """Reviewer probe 2: the move resets to 0% at +5 min, the shared SQLite file is lost at
    +8 min, and NVDA crosses again to -4.6% at +10 min. Mongo returns between the crossing
    and its alert (605 s) or after it: one new alert, a distinct id, both rows kept."""
    clock = FakeClock(day)
    fake, prior = await mongo_with_nvda_alert(clock, market_at(clock, day, -4.5))
    fake.down = True
    start = clock.now()
    market = market_at(clock, day, -4.5)
    market.set_move("NVDA", start + 5 * MIN, 0.0)
    market.set_move("NVDA", start + 10 * MIN, -4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(start + 8 * MIN)
        await restart(box, how)
        await clock.run_until(start + recover_s * MIN / 60)
        fake.down = False
        await clock.run_until(start + 20 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        [push] = new_alerts(await box.events())
        assert push.payload["tickers"] == ["NVDA"] and push.payload["id"] != prior.id
        rows = {a.id: a for a in await remote_on(fake).alerts()}
        assert set(rows) == {prior.id, push.payload["id"]}
        assert rows[prior.id] == prior  # recovery never rewrites the earlier row
        # the standing move stays silent after another restart, with or without SQLite
        await restart(box, how)
        await clock.run_until(clock.now() + 5 * MIN)
        assert new_alerts(await box.events()) == [push]
        assert set(rows) == {a.id for a in await remote_on(fake).alerts()}
    finally:
        await box.stop()


@pytest.mark.parametrize("how", ["wipe", "crash_wipe"])
async def test_sqlite_lost_twice_in_one_outage_still_holds(tmp_path: Path, how: str) -> None:
    """Each new file starts unknown again: an arm raised before the loss is replaced, so
    whatever fired on it (now forgotten) can never share an id with a later alert."""
    day = DAYS[0]
    clock = FakeClock(day)
    fake, prior = await mongo_with_nvda_alert(clock, market_at(clock, day, -4.5))
    fake.down = True
    start = clock.now()
    market = market_at(clock, day, -4.5)
    market.set_move("NVDA", start + 5 * MIN, 0.0)
    market.set_move("NVDA", start + 10 * MIN, -4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(start + 8 * MIN)
        await restart(box, how)
        await clock.run_until(start + 14 * MIN)
        [push] = new_alerts(await box.events())  # sent with Mongo still away
        for _ in range(2):  # the file that knew about ``push`` is lost, twice
            await restart(box, how)
            await clock.run_until(clock.now() + 3 * MIN)
            assert new_alerts(await box.events()) == [push]
        fake.down = False
        await clock.run_until(clock.now() + 5 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert new_alerts(await box.events()) == [push]
        rows = {a.id: a for a in await remote_on(fake).alerts()}
        assert rows[prior.id] == prior and push.payload["id"] != prior.id
        # nothing else was written; while the snapshot survives it still knows the alert,
        # so the row queued in the lost file is queued again and reaches Mongo
        assert set(rows) <= {prior.id, push.payload["id"]}
        if how == "wipe":
            assert set(rows) == {prior.id, push.payload["id"]}
    finally:
        await box.stop()


# ------------------------------- round 6: a snapshot older than the last alert, SQLite lost
class PatchyMarket(FakeMarket):
    """NVDA quotes fail (HTTP 503 from both providers) until ``nvda_back``; the other
    tickers keep quoting, so polls succeed with NVDA missing."""

    nvda_back: datetime | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.nvda_back is not None and self.clock.now() < self.nvda_back:
            query = request.url.query.decode()
            if "NVDA" in query and request.url.path.endswith(("/quote", "/snapshots")):
                return httpx.Response(503, json={"error": "scripted outage"})
        return super().handle(request)


@pytest.mark.parametrize(
    ("day", "pct", "back", "nvda_fails"),
    spread(
        DAYS[1:],
        [4.5, -7.5],
        [12, 5],
        [False, True],
        fast=2,
        keep={(DAYS[1], -7.5, 12, True), (DAYS[2], 4.5, 5, True)},
    ),
)
async def test_new_sqlite_file_is_unknown_even_with_an_older_snapshot(
    tmp_path: Path, day: datetime, pct: float, back: int, nvda_fails: bool
) -> None:
    """Full reviewer probe A. A healthy run saves a snapshot at 0%, then alerts. The
    older snapshot is put back, ``local.sqlite3`` is lost and Mongo is down: the snapshot
    knows no hold and no alert, yet the new file makes NVDA unknown, so the standing move
    is held until Mongo returns with its row. With NVDA's quote failing at first, the
    snapshot's 0% is not taken for the first quote either."""
    clock = FakeClock(day)
    market = PatchyMarket(clock)
    market.set_move("NVDA", day, 0.0)
    market.set_move("NVDA", day + 3 * MIN, pct)
    fake = FakeMongo()
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(day + 2.5 * MIN)
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "old.json")
        await clock.run_until(day + 8 * MIN)
        [first] = new_alerts(await box.events())
        [row] = await remote_on(fake).alerts()
        await box.stop()
        shutil.copy(tmp_path / "old.json", box.state / SNAPSHOT_FILE)
        box.lose_sqlite()
        fake.down = True
        again = clock.now()
        if nvda_fails:
            market.nvda_back = again + 2 * MIN
        await box.start()
        # The failed quotes can open the provider breaker, so the first live NVDA quote
        # has no fixed minute: wait for it, with nothing pushed meanwhile.
        for half_minute in range(4, 24):
            await clock.run_until(again + half_minute * MIN / 2)
            if (await box.eng.health())["held_moves"]:
                break
        step = box.eng.gates.rung_of(pct) * (1 if pct > 0 else -1)
        assert (await box.eng.health())["held_moves"] == {"NVDA": step}
        assert new_alerts(await box.events()) == [first]
        await clock.run_until(max(clock.now(), again + back * MIN))
        fake.down = False
        await clock.run_until(clock.now() + 10 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert new_alerts(await box.events()) == [first]
        assert await remote_on(fake).alerts() == [row]
        assert (await box.eng.health())["held_moves"] == {}
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_third_crossing_after_sqlite_loss_gets_its_own_id(
    tmp_path: Path, day: datetime
) -> None:
    """Full reviewer probe B. Mongo is down from the start with nothing local. NVDA alerts
    on a raised re-arm counter, the snapshot is saved, the move resets and alerts again on
    the next counter. The older snapshot is put back and ``local.sqlite3`` is lost: the
    restored counter is the one the forgotten second alert used, so it is renewed. After
    another reset the third crossing gets an id of its own, and Mongo keeps what it can
    still be told (the first from the snapshot, the third) without rewriting a row."""
    clock = FakeClock(day)
    market = FakeMarket(clock)
    for minute, pct in [(0, 0.0), (3, 4.6), (10, 0.0), (14, 4.6), (22, 0.0), (26, 4.6)]:
        market.set_move("NVDA", day + minute * MIN, pct)
    fake = FakeMongo()
    fake.down = True
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(day + 9 * MIN)
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "old.json")
        await clock.run_until(day + 20 * MIN)
        assert len(new_alerts(await box.events())) == 2
        await box.stop()
        shutil.copy(tmp_path / "old.json", box.state / SNAPSHOT_FILE)
        box.lose_sqlite()
        await box.start()
        await clock.run_until(day + 35 * MIN)
        ids = [e.payload["id"] for e in new_alerts(await box.events())]
        assert len(ids) == 3 and len(set(ids)) == 3
        fake.down = False
        await clock.run_until(day + 40 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert [e.payload["id"] for e in new_alerts(await box.events())] == ids
        assert {a.id for a in await remote_on(fake).alerts()} == {ids[0], ids[2]}
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_older_snapshot_hold_cannot_let_a_higher_step_repeat(
    tmp_path: Path, day: datetime
) -> None:
    """Mongo is down with nothing local and NVDA stands at +4.5%: the 4% step is held and
    the snapshot is saved. The move then reaches +7.5%: the same standing move, so the
    hold goes up to the 7% step and nothing is pushed (fix round 9; until then this test
    expected the 7% step to alert here). The older snapshot is put back and
    ``local.sqlite3`` is lost. The snapshot's hold at 4% says nothing about what happened
    after it, so the first live quote is judged afresh: the 7% step is held, not pushed,
    also after Mongo returns without a row."""
    clock = FakeClock(day)
    market = market_at(clock, day, 4.5)
    market.set_move("NVDA", day + 4 * MIN, 7.5)
    fake = FakeMongo()
    fake.down = True
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(day + 3 * MIN)
        assert (await box.eng.health())["held_moves"] == {"NVDA": 4}
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "old.json")
        await clock.run_until(day + 8 * MIN)
        assert new_alerts(await box.events()) == []
        assert (await box.eng.health())["held_moves"] == {"NVDA": 7}
        await box.stop()
        shutil.copy(tmp_path / "old.json", box.state / SNAPSHOT_FILE)
        box.lose_sqlite()
        await box.start()
        await clock.run_until(day + 12 * MIN)
        assert (await box.eng.health())["held_moves"] == {"NVDA": 7}
        fake.down = False
        await clock.run_until(day + 17 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert new_alerts(await box.events()) == []
        assert (await box.eng.health())["held_moves"] == {"NVDA": 7}
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_reset_in_an_older_snapshot_cannot_release_a_later_alert(
    tmp_path: Path, day: datetime
) -> None:
    """NVDA alerts at +4.5% with Mongo up and resets to 0%; the snapshot is saved there.
    Mongo goes down and a new +4.6% crossing is pushed. The older snapshot is put back,
    ``local.sqlite3`` is lost and NVDA's quote fails at first, so the only NVDA price in
    hand is the snapshot's 0%. That price is no live quote: it is not recorded as a reset
    seen in this outage, and when Mongo returns with only the first row the standing
    move stays held instead of being pushed a third time."""
    clock = FakeClock(day)
    market = PatchyMarket(clock)
    market.set_move("NVDA", day, 0.0)
    market.set_move("NVDA", day + 3 * MIN, 4.5)
    market.set_move("NVDA", day + 10 * MIN, 0.0)
    market.set_move("NVDA", day + 14 * MIN, 4.6)
    fake = FakeMongo()
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(day + 12 * MIN)
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "old.json")
        fake.down = True
        await clock.run_until(day + 20 * MIN)
        pushed = new_alerts(await box.events())
        assert len({e.payload["id"] for e in pushed}) == 2
        await box.stop()
        shutil.copy(tmp_path / "old.json", box.state / SNAPSHOT_FILE)
        box.lose_sqlite()
        again = clock.now()
        market.nvda_back = again + 2 * MIN
        await box.start()
        for half_minute in range(4, 24):
            await clock.run_until(again + half_minute * MIN / 2)
            if (await box.eng.health())["held_moves"]:
                break
        assert (await box.eng.health())["held_moves"] == {"NVDA": 4}
        fake.down = False
        await clock.run_until(clock.now() + 10 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert new_alerts(await box.events()) == pushed
        assert (await box.eng.health())["held_moves"] == {"NVDA": 4}
    finally:
        await box.stop()
