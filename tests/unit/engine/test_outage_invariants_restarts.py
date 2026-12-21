"""Rules (v) and (vi) of ``test_outage_invariants.py`` (fix round 7, PR #25 review of
dad06f5) over two restarts. A file of its own only so that the test workers can run it
beside the other invariants."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from newsengine.clock import FakeClock
from tests.fakes.fake_mongo import FakeMongo
from tests.unit.engine.test_outage_invariants import (
    LOSSES,
    MOVE,
    NOTHING_LEFT,
    Watch,
    flat_then,
    held,
    up_hold,
)
from tests.unit.engine.test_outage_merge import DAYS, HOW_NAMES, restart, spread
from tests.unit.engine.test_outage_restart import MIN, Box
from tests.unit.store.test_durable import remote_on


@pytest.mark.parametrize(
    ("day", "first", "outages", "mid", "second"),
    spread(
        DAYS[1:],
        LOSSES,
        [1, 2],
        [3.5, -3.5],
        HOW_NAMES,
        fast=2,
        keep={
            (DAYS[1], NOTHING_LEFT, 2, 3.5, "crash"),  # reviewer finding 1
            (DAYS[2], NOTHING_LEFT, 2, -3.5, "none"),  # reviewer finding 2
            (DAYS[1], NOTHING_LEFT, 1, 3.5, "wipe"),  # the snapshot's copy of the hold
        },
    ),
)
async def test_a_delivered_or_held_step_is_never_pushed_again(
    tmp_path: Path, day: datetime, first: str, outages: int, mid: float, second: str
) -> None:
    """Rules (v) and (vi) over two restarts. Empty state, Mongo down, one +7.5% push.
    Restart one loses ``first``. Mongo returns in between (two outages) or stays away
    (one). The move eases to +3.5% or flips to -3.5%: neither is a reset. Restart two
    loses ``second`` with Mongo down, and the move returns to +7.5%.

    While any source still knows the step as delivered or held, it is not pushed again
    and the hold is never lowered. Only when the second restart leaves nothing at all is
    the return a step crossed live over a held first quote: it alerts, under a new id
    [D-24, owner ruling of round 10]."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = flat_then(clock, day)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 8 * MIN)
        [push] = await watch.check()
        await restart(box, first)
        await clock.run_until(day + 11 * MIN)
        fake.down = outages == 1
        await clock.run_until(day + 16 * MIN)
        known = first != NOTHING_LEFT  # some local source still has the alert as delivered
        before = await held(box)
        # Held when nothing knows the step, and next to the snapshot's delivered step when
        # the SQLite file is new and Mongo has not answered yet (history unknown, D-24).
        unanswered = first == "wipe" and outages == 1
        assert before == ({} if known and not unanswered else {"NVDA": 7})
        market.set_move("NVDA", day + 16 * MIN, mid)
        await clock.run_until(day + 19 * MIN)
        assert await held(box) == before, "a move that only eased or flipped is no reset"
        fake.down = True
        await restart(box, second)
        market.set_move("NVDA", day + 22 * MIN, MOVE)
        await clock.run_until(day + 21 * MIN)
        if second != NOTHING_LEFT:  # before the return: the hold itself came through
            assert known or up_hold(await held(box)) == 7, "the hold was lowered or dropped"
        await clock.run_until(day + 27 * MIN)
        pushes = await watch.check()
        if second == NOTHING_LEFT:
            # Nothing knew the step. The first quote of that run is held at the first
            # step (on either side); the return to +7.5% is a higher step crossed live,
            # which always alerts, under an id of its own (owner ruling, round 10; in
            # round 9 this test expected no second push here).
            assert pushes[:1] == [push] and len(pushes) == 2
            assert pushes[1].payload["ladder_level"] == 7
            assert pushes[1].payload["id"] != push.payload["id"]
        else:
            assert pushes == [push]
            assert known or up_hold(await held(box)) == 7, "the hold was lowered or dropped"
        fake.down = False
        await clock.run_until(day + 32 * MIN)
        assert await watch.settled() == pushes
        stored = [a.id for a in await remote_on(fake).alerts() if a.ladder_level]
        kept = known and (outages == 2 or second != NOTHING_LEFT)
        assert (push.payload["id"] in stored) == kept
        assert len(stored) == int(kept) + int(second == NOTHING_LEFT)
        if second != NOTHING_LEFT:
            assert known or up_hold(await held(box)) == 7
    finally:
        await box.stop()
