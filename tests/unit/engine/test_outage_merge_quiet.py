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
from tests.unit.engine.test_outage_merge import HOWS, SLOW, restart
from tests.unit.engine.test_outage_restart import MIN, Box, mongo_with_nvda_alert, nvda_market
from tests.unit.store.test_durable import NOW, remote_on

# ------------------------------------------------- finding 1: an observed reset survives


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize(
    "recover_s", [pytest.param(180, marks=SLOW), 490, 605, pytest.param(840, marks=SLOW)]
)
@pytest.mark.parametrize("dip", [None, 3.2])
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
        assert await box.events() == []
        assert await remote_on(fake).alerts() == [prior]
    finally:
        await box.stop()


# ------------------------------------- finding 2: locally known alerts are not forgotten
