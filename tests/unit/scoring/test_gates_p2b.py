"""Council package P2b in the gates: split days, news inside a market-wide drop, a cause that
is replaced, old story state [O-81, O-85]."""

from __future__ import annotations

from datetime import timedelta

import pytest

from newsengine.models import AlertKind, Corroboration, Tier
from newsengine.taxonomy import EventType
from tests.fakes.prices import et
from tests.fakes.scenarios import bare_gates, cand

E = EventType
T0 = et(2026, 12, 17, 10, 0)  # 15:00 London, inside the work window
M = timedelta(minutes=1)
CONFIRMED = Corroboration.CONFIRMED


# ------------------------------------------------------------------ split day [O-32]
@pytest.mark.parametrize("move", [-75.0, -50.0, -90.0, 100.0])
def test_a_step_at_a_split_ratio_is_held_even_with_a_story(move: float) -> None:
    gates = bare_gates()
    step = cand(at=T0, move=move, level=10, kind=AlertKind.NEWS_AND_MOVE, story_id="split")
    res = gates.apply(step, T0)
    assert res.action == "hold" and res.trace[-1] == "split_guard:hold"
    exit_ = cand(
        at=T0,
        move=move,
        level=None,
        kind=AlertKind.CRITICAL_NEWS,
        origin="news",
        story_id="exit",
        corroboration=CONFIRMED,
        event_type=E.EXEC_EXIT.value,
    )
    pushed = gates.apply(exit_, T0 + M)
    assert pushed.action == "new" and pushed.alert and pushed.alert.tier is Tier.INTERRUPT


def test_a_real_crash_with_a_story_still_pushes() -> None:
    step = cand(at=T0, move=-42.0, level=10, kind=AlertKind.NEWS_AND_MOVE, story_id="s")
    res = bare_gates().apply(step, T0)
    assert res.action == "new" and res.alert and res.alert.tier is Tier.INTERRUPT
