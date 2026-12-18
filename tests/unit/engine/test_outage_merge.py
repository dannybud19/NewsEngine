"""Fix round 4 (PR #25 review of 597fd81): recovery and degraded startup merge three
sources of gate history (Mongo, the SQLite alert cache and snapshot, the live gates).

Two rules, tested as a matrix through ``Engine.start()`` with the real ``DurableStore``:
a reset or alert the engine saw itself is never undone by stored history arriving later,
and a step that local evidence proves fired stays fired until a real reset.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from tests.fakes.market import FakeMarket
from tests.unit.engine.test_outage_restart import MIN, Box, mongo_with_nvda_alert, nvda_market
from tests.unit.store.test_durable import NOW, remote_on

NEW = ("alert", "alert_deferred")
# Both weeks in which US and UK clocks disagree, plus the default test day.
DAYS = [
    NOW,
    datetime(2026, 3, 16, 15, 0, tzinfo=NOW.tzinfo),
    datetime(2026, 10, 28, 15, 0, tzinfo=NOW.tzinfo),
]
# The fast suite runs the corners of each matrix; ``make check-all`` runs all of it.
SLOW = pytest.mark.slow
HOWS = ["none", pytest.param("stop", marks=SLOW), "crash"]


def new_alerts(events: list[Any]) -> list[Any]:
    """Interrupts and digest deferrals: each is one new alert, however it is delivered."""
    return [e for e in events if e.type in NEW]


async def restart(box: Box, how: str) -> None:
    if how != "none":
        await box.stop(crash=how == "crash")
        await box.start()


# ------------------------------------------------- finding 1: an observed reset survives
@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize(
    "recover_s",
    [
        pytest.param(180, marks=SLOW),
        330,
        490,
        605,
        620,
        pytest.param(650, marks=SLOW),
        700,
        pytest.param(760, marks=SLOW),
        840,
    ],
)
async def test_observed_reset_survives_recovery_at_any_moment(
    tmp_path: Path, recover_s: int, how: str
) -> None:
    """Mongo holds an earlier +4.5% NVDA alert, local state is empty. The move resets to 0%
    at +5 min and crosses again at +10 min. Wherever Mongo returns (before the reset,
    before the crossing, between crossing, confirm and publication, or after), the second
    crossing is alerted once under its own id and both rows are kept [O-51]."""
    clock = FakeClock(NOW)
    fake, prior = await mongo_with_nvda_alert(clock, nvda_market(clock))
    fake.down = True
    start = clock.now()
    market = nvda_market(clock)
    market.set_move("NVDA", start + 5 * MIN, 0.0)
    market.set_move("NVDA", start + 10 * MIN, 4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        steps = sorted({recover_s, 480})  # 480 s: after the reset, where the restart happens
        for at in steps:
            await clock.run_until(start + at * MIN / 60)
            if at == recover_s:
                fake.down = False
            if at == 480:
                await restart(box, how)
        await clock.run_until(start + 20 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        [push] = new_alerts(await box.events())
        assert push.payload["tickers"] == ["NVDA"] and push.payload["id"] != prior.id
        rows = {a.id: a for a in await remote_on(fake).alerts()}
        assert set(rows) == {prior.id, push.payload["id"]}
        assert rows[prior.id] == prior  # recovery never rewrites the earlier row
        assert (await box.eng.health())["held_moves"] == {}
        # the still-standing move does not alert again, also after one more restart
        await restart(box, "crash")
        await clock.run_until(clock.now() + 5 * MIN)
        assert new_alerts(await box.events()) == [push]
        assert len(await remote_on(fake).alerts()) == 2
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:], ids=["march_16", "october_28"])
@pytest.mark.parametrize("how", ["none", "crash"])
async def test_observed_reset_survives_recovery_in_dst_mismatch_weeks(
    tmp_path: Path, day: datetime, how: str
) -> None:
    """The reviewer's probe: Mongo back 605 s in, between the crossing and its alert."""
    clock = FakeClock(day)
    seed = FakeMarket(clock)
    seed.set_move("NVDA", day, 4.5)
    fake, prior = await mongo_with_nvda_alert(clock, seed)
    fake.down = True
    start = clock.now()
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 4.5)
    market.set_move("NVDA", start + 5 * MIN, 0.0)
    market.set_move("NVDA", start + 10 * MIN, 4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(start + 8 * MIN)
        assert (await box.eng.health())["held_moves"] == {}
        await restart(box, how)
        await clock.run_until(start + 605 * MIN / 60)
        assert new_alerts(await box.events()) == []
        fake.down = False
        await clock.run_until(start + 20 * MIN)
        [push] = new_alerts(await box.events())
        assert push.payload["id"] != prior.id
        assert {a.id for a in await remote_on(fake).alerts()} == {prior.id, push.payload["id"]}
    finally:
        await box.stop()


@pytest.mark.parametrize("how", ["stop", "crash"])
async def test_observed_reset_survives_a_restart_that_finds_mongo(tmp_path: Path, how: str) -> None:
    """Recovery by restart instead of by the drainer: the engine stops between the
    crossing and its alert, and the next start reads Mongo straight away."""
    clock = FakeClock(NOW)
    fake, prior = await mongo_with_nvda_alert(clock, nvda_market(clock))
    fake.down = True
    start = clock.now()
    market = nvda_market(clock)
    market.set_move("NVDA", start + 5 * MIN, 0.0)
    market.set_move("NVDA", start + 10 * MIN, 4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(start + 605 * MIN / 60)
        assert new_alerts(await box.events()) == []
        fake.down = False
        await restart(box, how)
        await clock.run_until(start + 20 * MIN)
        [push] = new_alerts(await box.events())
        assert push.payload["id"] != prior.id
        assert {a.id for a in await remote_on(fake).alerts()} == {prior.id, push.payload["id"]}
    finally:
        await box.stop()
