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
from tests.unit.engine.test_outage_cache import lose, seven_percent_run
from tests.unit.engine.test_outage_merge import HOWS, SLOW, new_alerts, restart
from tests.unit.engine.test_outage_restart import MIN
from tests.unit.store.test_durable import NOW, remote_on

MINUTES = [3, 8, pytest.param(11.5, marks=SLOW), 12, pytest.param(30, marks=SLOW)]
LOST = pytest.mark.parametrize(
    ("snapshot", "sqlite"),
    [(True, True), (False, True), (True, False)],
    ids=["both", "sqlite", "snapshot"],
)


async def real_reset_case(
    tmp_path: Path, snapshot: bool, sqlite: bool, how: str, recover_min: float
) -> None:
    """Same start, but the move really resets to 0% at +5 min and returns to +7.5% at
    +11 min: one new alert under its own id, and both rows end up in Mongo."""
    clock = FakeClock(NOW)
    box, first = await seven_percent_run(tmp_path, clock)
    await box.stop()
    [stored] = await remote_on(box.fake).alerts()
    lose(box, snapshot=not snapshot, sqlite=not sqlite)
    box.fake.down = True
    start = clock.now()
    box.market.set_move("NVDA", start + 5 * MIN, 0.0)
    box.market.set_move("NVDA", start + 11 * MIN, 7.5)
    await box.start()
    try:
        for at in sorted({recover_min, 8.5}):
            await clock.run_until(start + at * MIN)
            if at == recover_min:
                box.fake.down = False
            if at == 8.5:
                await restart(box, how)
        await clock.run_until(start + 35 * MIN)
        events = new_alerts(await box.events())
        assert [e.payload["id"] for e in events[:1]] == [first.payload["id"]]
        [_, second] = events
        assert second.payload["id"] != first.payload["id"] and second.payload["ladder_level"] == 7
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        rows = {a.id: a for a in await remote_on(box.fake).alerts()}
        assert set(rows) == {first.payload["id"], second.payload["id"]}
        assert rows[stored.id] == stored  # recovery never rewrites the earlier row
    finally:
        await box.stop()


@pytest.mark.parametrize("recover_min", MINUTES)
@pytest.mark.parametrize("how", HOWS)
@LOST
async def test_locally_known_step_fires_again_only_after_a_real_reset(
    tmp_path: Path, snapshot: bool, sqlite: bool, how: str, recover_min: float
) -> None:
    await real_reset_case(tmp_path, snapshot, sqlite, how, recover_min)
