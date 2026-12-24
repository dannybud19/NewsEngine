"""A dead price stops every price row and early move, never the news [O-33, O-84]."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta

import pytest

from newsengine.models import AlertKind, Freshness, Tier
from newsengine.scoring.candidates import AlertCandidate
from newsengine.taxonomy import EventType
from tests.fakes.stories import story
from tests.unit.scoring.test_decide_news import T0, Flow, heavy_earnings, state

M = timedelta(minutes=1)
E = EventType


def dead(price: float, t: datetime) -> object:
    return dataclasses.replace(state(price, t), freshness=Freshness.DEAD)


def decide(f: Flow, t: datetime, price: float, stories: list, *, alive: bool = False) -> list:
    """``t`` moves the observation too, so only the freshness can stop a confirmation."""
    st = state(price, t) if alive else dead(price, t)
    out = f.decider.evaluate("NVDA", t, st, stories)
    f.log.extend((c, f.gates.apply(c, t)) for c in out)
    return out


@pytest.mark.parametrize("price", [104.6, 95.4, 102.6, 108.0])
def test_a_dead_price_makes_no_price_row(price: float) -> None:
    """Kills audit mutant 6 (the Decider accepts DEAD prices)."""
    f = Flow()
    for i in range(6):
        assert decide(f, T0 + i * M, price, []) == []
    # and the dead polls did not count: a live price confirms from the start
    assert decide(f, T0 + 6 * M, price, [], alive=True) == []
    assert decide(f, T0 + 7 * M, price, [], alive=True) != []


def test_a_level_confirmed_live_does_not_fire_on_a_dead_price() -> None:
    f = Flow()
    decide(f, T0, 104.6, [], alive=True)
    assert decide(f, T0 + M, 104.6, [], alive=True)
    assert decide(f, T0 + 2 * M, 104.6, []) == []


def test_a_dead_price_makes_no_early_move() -> None:
    f = Flow()
    s = heavy_earnings()
    rows: list[AlertCandidate] = []
    for i in range(1, 6):
        rows += decide(f, T0 + i * M, 97.0, [s])
    assert {c.tier for c in rows} == {Tier.DIGEST}  # the heavy story itself is still digested
    assert all(c.price_stale and c.move_since_news is None for c in rows)
    assert not f.pushes()


def test_critical_news_passes_and_a_later_real_step_still_pushes() -> None:
    f = Flow()
    s = story(E.EXEC_EXIT, outlets=("reuters", "bloomberg"), first_seen=T0, first_seen_price=92.0)
    # the last known price is 8% down on the close: a number from last night, never shown
    [c] = decide(f, T0 + M, 92.0, [s])
    assert c.kind is AlertKind.CRITICAL_NEWS and c.price_stale
    assert c.move_day == pytest.approx(-8.0)
    [pushed] = f.pushes()
    assert pushed.alert is not None and pushed.alert.price_stale
    assert f.gates.stories[s.id].max_ladder == 0
    # past the 60 min cooldown the first live 4% step is a new one for him
    for i in range(70, 74):
        s.last_seen = T0 + i * M
        decide(f, T0 + i * M, 95.5, [s], alive=True)
    assert [r.alert.ladder_level for r in f.pushes() if r.alert] == [None, 4]


def test_a_digested_story_does_not_push_on_an_old_number() -> None:
    """Last night's -8% is no step above the digest: nothing new happened since [O-41]."""
    f = Flow()
    early = T0 - timedelta(hours=6, minutes=10)  # 08:50 in London, before work
    s = story(
        E.EXEC_EXIT, outlets=("reuters", "bloomberg"), first_seen=early, first_seen_price=92.0
    )
    decide(f, early + M, 92.0, [s])
    [row] = f.new_rows(Tier.DIGEST_PRIORITY)
    assert row.alert is not None and row.alert.deferred and row.alert.price_stale
    f.gates.mark_digested(s.id, 0, early + 10 * M)
    for i in range(11, 16):
        decide(f, early + i * M, 92.0, [s])
    assert not f.pushes()


def test_the_first_live_price_replaces_a_dead_one_in_the_waiting_row() -> None:
    f = Flow()
    early = T0 - timedelta(hours=6, minutes=10)
    s = story(
        E.EXEC_EXIT, outlets=("reuters", "bloomberg"), first_seen=early, first_seen_price=92.0
    )
    decide(f, early + M, 92.0, [s])
    decide(f, early + 2 * M, 99.0, [s], alive=True)
    decide(f, early + 3 * M, 92.0, [s])  # dead again: the live number stays
    [row] = [a for a in f.gates.alerts.values() if a.story_id == s.id]
    assert not row.price_stale and row.move_pct == pytest.approx(-1.0)
    assert not f.pushes()
