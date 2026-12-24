"""Council package P2b in the gates: split days, news inside a market-wide drop, a cause that
is replaced, old story state [O-81, O-85]."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from newsengine.models import Alert, AlertKind, Cause, Corroboration, Tier
from newsengine.scoring.candidates import AlertCandidate
from newsengine.scoring.gates import AlertGates
from newsengine.taxonomy import EventType
from tests.fakes.prices import et
from tests.fakes.scenarios import DAY, bare_gates, cand

E = EventType
T0 = et(2026, 12, 17, 10, 0)  # 15:00 London, inside the work window
M = timedelta(minutes=1)
CONFIRMED = Corroboration.CONFIRMED


def news(story: str, at: datetime, move: float = -4.5) -> AlertCandidate:
    return cand(
        at=at,
        move=move,
        level=None,
        kind=AlertKind.CRITICAL_NEWS,
        origin="news",
        story_id=story,
        corroboration=CONFIRMED,
        event_type=E.EXEC_EXIT.value,
    )


# ------------------------------------------------------------------ split day [O-32]
@pytest.mark.parametrize("move", [-75.0, -50.0, -90.0, 100.0])
def test_a_step_at_a_split_ratio_is_held_even_with_a_story(move: float) -> None:
    gates = bare_gates()
    step = cand(at=T0, move=move, level=10, kind=AlertKind.NEWS_AND_MOVE, story_id="split")
    res = gates.apply(step, T0)
    assert res.action == "hold" and res.trace[-1] == "split_guard:hold"
    pushed = gates.apply(news("exit", T0, move), T0 + M)
    assert pushed.action == "new" and pushed.alert and pushed.alert.tier is Tier.INTERRUPT


def test_a_real_crash_with_a_story_still_pushes() -> None:
    step = cand(at=T0, move=-42.0, level=10, kind=AlertKind.NEWS_AND_MOVE, story_id="s")
    res = bare_gates().apply(step, T0)
    assert res.action == "new" and res.alert and res.alert.tier is Tier.INTERRUPT


# ------------------------------------------------------------------ a better cause [O-81]
def step(story: str | None, cause: Cause | None, at: datetime, level: int = 4) -> AlertCandidate:
    kind = AlertKind.NEWS_AND_MOVE if story else AlertKind.PRICE_ONLY
    return cand(at=at, move=-4.5, level=level, kind=kind, story_id=story, cause=cause)


def named(gates: AlertGates, story: str, cause: Cause, at: datetime = T0) -> Alert:
    alert = gates.apply(step(story, cause, at), at).alert
    assert alert is not None
    alert.cause = cause  # the composer does this in the engine
    return alert


def test_a_better_cause_replaces_a_weaker_one_once() -> None:
    gates = bare_gates()
    first = named(gates, "listicle", Cause.NONE)
    key = first.dedupe_key
    res = gates.apply(step("fine", Cause.POSSIBLE, T0 + 9 * M), T0 + 9 * M)
    assert res.action == "update" and res.cause_changed and res.alert is not None
    row = res.alert
    row.cause = Cause.POSSIBLE
    assert row.id == first.id and row.story_id == "fine" and row.dedupe_key == key
    # a second story never takes its place, however good, and nor does the first one again
    for story, cause in (("ban", Cause.LIKELY), ("listicle", Cause.NONE)):
        assert gates.apply(step(story, cause, T0 + 12 * M), T0 + 12 * M).action == "drop"
    # but the story that is there may be confirmed
    res = gates.apply(step("fine", Cause.LIKELY, T0 + 15 * M), T0 + 15 * M)
    assert res.action == "update" and res.cause_changed


@pytest.mark.parametrize(
    ("old", "new", "minutes"),
    [
        (Cause.POSSIBLE, Cause.POSSIBLE, 5),
        (Cause.LIKELY, Cause.LIKELY, 5),
        (Cause.LIKELY, Cause.POSSIBLE, 5),
        (Cause.NONE, Cause.LIKELY, 121),
    ],
)
def test_no_replacement(old: Cause, new: Cause, minutes: int) -> None:
    gates = bare_gates()
    named(gates, "a", old)
    at = T0 + minutes * M
    assert gates.apply(step("b", new, at), at).action == "drop"


@pytest.mark.parametrize("how", ["running", "snapshot", "stored rows"])
def test_neither_story_pushes_again_after_a_replacement(how: str) -> None:
    gates = bare_gates()
    named(gates, "a", Cause.POSSIBLE)
    row = gates.apply(step("b", Cause.LIKELY, T0 + 5 * M), T0 + 5 * M).alert
    assert row is not None
    row.cause = Cause.LIKELY
    after = gates if how == "running" else bare_gates()
    if how == "snapshot":
        after.restore(json.loads(json.dumps(gates.state_snapshot())))
    elif how == "stored rows":
        after.rebuild_from_alerts([Alert.model_validate_json(row.model_dump_json())], DAY)
    at = T0 + 90 * M
    for story in ("a", "b"):
        assert after.apply(news(story, at), at).action == "update"
    assert after.apply(step("c", Cause.LIKELY, at), at).action == "drop"


# ------------------------------------------------------------------ old story state
def test_only_old_closed_and_delivered_story_alerts_are_forgotten() -> None:
    gates = bare_gates()
    night = T0 + timedelta(hours=8)  # 23:00 in London: digest rows are deferred
    for story in ("pushed", "still open"):
        gates.apply(news(story, T0), T0)
    for story in ("digested", "waiting"):
        gates.apply(news(story, night), night)
    ids = {a.story_id: a.id for a in gates.story_alerts.values()}
    gates.note_delivered(ids["digested"], "digest", night)
    week = night + timedelta(days=7)
    assert gates.prune(T0 + timedelta(days=7), ()) == []
    gates.prune(week + M, {"still open"})
    assert {a.story_id for a in gates.story_alerts.values()} == {"still open", "waiting"}
    assert set(gates.stories) == {"still open", "waiting"}
    # the open story still cannot push twice
    assert gates.apply(news("still open", week + M), week + M).action == "update"
