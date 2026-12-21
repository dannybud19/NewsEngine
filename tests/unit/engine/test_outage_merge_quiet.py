"""Fix round 4 (PR #25 review of 597fd81): recovery and degraded startup merge three
sources of gate history (Mongo, the SQLite alert cache and snapshot, the live gates).

Two rules, tested as a matrix through ``Engine.start()`` with the real ``DurableStore``:
a reset or alert the engine saw itself is never undone by stored history arriving later,
and a step that local evidence proves fired stays fired until a real reset.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from newsengine.clock import FakeClock
from tests.unit.engine.test_outage_merge import HOW_NAMES, new_alerts, restart, spread
from tests.unit.engine.test_outage_restart import MIN, Box, mongo_with_nvda_alert, nvda_market
from tests.unit.store.test_durable import NOW, remote_on

# ------------------------------------------------- finding 1: an observed reset survives


@pytest.mark.parametrize(
    (
        "dip",
        "how",
        "recover_s",
    ),  # 3.2-crash_wipe-605 alone catches a 2.5% digest row restoring a raised re-arm counter.
    spread(
        [None, 3.2],
        HOW_NAMES,
        [180, 490, 605, 840],
        fast=6,
        keep={(3.2, "crash_wipe", 605), (3.2, "crash_wipe", 840)},
    ),
)
async def test_without_a_reset_recovery_never_repeats_the_stored_alert(
    tmp_path: Path, dip: float | None, recover_s: int, how: str
) -> None:
    """The other half of the rule: no reset under the re-arm level was seen (the move
    stays at +4.5%, or only dips to +3.2%), so the stored alert still covers it."""
    clock = FakeClock(NOW)
    fake, prior = await mongo_with_nvda_alert(clock, nvda_market(clock))
    fake.down = True
    start = clock.now()
    market = nvda_market(clock)
    if dip is not None:
        market.set_move("NVDA", start + 5 * MIN, dip)
        market.set_move("NVDA", start + 10 * MIN, 4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        for at in sorted({recover_s, 480}):
            await clock.run_until(start + at * MIN / 60)
            if at == recover_s:
                fake.down = False
            if at == 480:
                await restart(box, how)
        await clock.run_until(start + 20 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == 0
        rows = {a.id: a for a in await remote_on(fake).alerts()}
        assert rows[prior.id] == prior  # never rewritten
        if dip is not None and how == "crash_wipe":
            # Nothing local survived: this is a first start whose first quote is +3.2%.
            # That is under the first step but not under the re-arm level, so (as in
            # normal running) it is no reset: the 4% step is held [O-77] and the return
            # to +4.6% is not alerted again, whenever Mongo returns. Until round 6 this
            # case expected a second alert under a new id when Mongo was still away.
            del rows[prior.id]
            assert new_alerts(await box.events()) == []
            assert [a.ladder_level for a in rows.values()] == [0][: len(rows)]  # digest row
        else:
            assert await box.events() == []
            assert list(rows) == [prior.id]
    finally:
        await box.stop()


# ------------------------------------- finding 2: locally known alerts are not forgotten


async def test_digest_row_made_without_history_does_not_keep_the_raised_counter(
    tmp_path: Path,
) -> None:
    """Nothing local survives and the first quote is +2.7%: under the re-arm level, so a
    live reset, and a 2.5% digest row is made on the raised counter. Mongo returns before
    the +4.6% crossing is published. Rebuilding from that digest row must not bring the
    raised counter back: the new alert continues the stored counter, next to both rows."""
    clock = FakeClock(NOW)
    fake, prior = await mongo_with_nvda_alert(clock, nvda_market(clock))
    fake.down = True
    start = clock.now()
    market = nvda_market(clock)
    market.set_move("NVDA", start + 5 * MIN, 2.7)
    market.set_move("NVDA", start + 10 * MIN, 4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    try:
        await clock.run_until(start + 8 * MIN)
        await restart(box, "crash_wipe")
        await clock.run_until(start + 605 * MIN / 60)
        fake.down = False
        await clock.run_until(start + 20 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == 0
        [push] = new_alerts(await box.events())
        rows = {a.id: a for a in await remote_on(fake).alerts()}
        assert rows.pop(prior.id) == prior
        assert rows.pop(push.payload["id"]).arm == prior.arm + 1
        [digest_row] = rows.values()
        assert digest_row.ladder_level == 0
    finally:
        await box.stop()
