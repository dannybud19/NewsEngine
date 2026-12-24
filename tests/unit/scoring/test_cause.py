"""Which story is the cause of a move, and how sure the engine is [O-80, O-81]."""

from __future__ import annotations

from datetime import timedelta

import pytest

from newsengine.alerts.composer import name_cause
from newsengine.models import (
    Alert,
    AlertKind,
    Cause,
    Direction,
    ReasonStatus,
    ReferenceType,
    Session,
    SourceRef,
    Story,
    Tier,
)
from newsengine.scoring.cause import NAMED_TYPES, NEVER_QUOTED, grade, quotable
from newsengine.scoring.decide import Decider
from newsengine.scoring.score import judge
from newsengine.taxonomy import SPEC, EventType
from tests.fakes.scenarios import settings
from tests.fakes.stories import story
from tests.unit.scoring.test_decide_news import T0

E = EventType
M = timedelta(minutes=1)
BOTH = ("reuters", "bloomberg")


def test_every_type_is_named_or_plain_or_never_quoted() -> None:
    plain = set(SPEC) - NAMED_TYPES - NEVER_QUOTED
    assert plain == {E.PRODUCT, E.LEGAL_MINOR, E.OTHER}
    assert not NAMED_TYPES & NEVER_QUOTED


@pytest.mark.parametrize(
    ("kind", "outlets", "expected"),
    [
        (E.GOV_ACTION, BOTH, Cause.LIKELY),
        (E.GOV_ACTION, ("reuters",), Cause.POSSIBLE),
        (E.ANALYST, ("cnbc", "techcrunch"), Cause.POSSIBLE),
        (E.PRODUCT, BOTH, Cause.NONE),
        (E.OPINION, BOTH, Cause.NONE),
        (E.INSIDER, BOTH, Cause.NONE),
    ],
)
def test_grade(kind: EventType, outlets: tuple[str, ...], expected: Cause) -> None:
    assert grade(story(kind, outlets=outlets)) is expected


def pick(*stories: Story) -> str:
    chosen = Decider.attached_story("NVDA", T0 + 30 * M, stories)
    assert chosen is not None
    return chosen.event_type.value


def at(kind: EventType, minute: int, outlets: tuple[str, ...] = ("reuters",)) -> Story:
    seen = T0 + minute * M
    return story(kind, outlets=outlets, first_seen=seen, last_seen=seen)


def test_choice_is_grade_then_severity_then_newest() -> None:
    ban, listicle = at(E.GOV_ACTION, 1), at(E.OPINION, 20)
    assert pick(ban, listicle) == "gov_action"
    # a confirmed smaller event beats an unconfirmed bigger one
    assert pick(ban, at(E.ANALYST, 0, BOTH)) == "analyst"
    assert pick(ban, at(E.ANALYST, 20)) == "gov_action"
    first, last = at(E.MA_ACQUIRER, 1), at(E.SECURITY_INCIDENT, 9)  # the same severity
    assert pick(first, last) == pick(last, first) == "security_incident"
    assert pick(listicle) == "opinion"  # alone it stays attached: only the words change


def ladder_row(reason: str, status: ReasonStatus = ReasonStatus.UNSUMMARISED) -> Alert:
    return Alert(
        id="al",
        tier=Tier.INTERRUPT,
        kind=AlertKind.NEWS_AND_MOVE,
        tickers=["NVDA"],
        story_id="s",
        session_day=T0.date(),
        ref_price=100.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        session=Session.REGULAR,
        direction=Direction.DOWN,
        ladder_level=4,
        reason=reason,
        reason_status=status,
        url="https://x.example/a",
        sources=[SourceRef(url="https://x.example/a", headline=reason, outlet="x")],
        created_at=T0,
        updated_at=T0,
    )


@pytest.mark.parametrize(
    ("kind", "outlets", "text"),
    [
        (E.GOV_ACTION, BOTH, "Likely cause: H"),
        (E.GOV_ACTION, ("reuters",), "Possible cause (1 outlet): H"),
        (E.PRODUCT, BOTH, "No clear cause yet. Latest headline: H"),
        (E.OPINION, BOTH, "No clear cause yet."),
        (E.INSIDER, (), "No clear cause yet."),
    ],
)
def test_words_of_a_price_step(kind: EventType, outlets: tuple[str, ...], text: str) -> None:
    a = ladder_row("H")
    key = a.dedupe_key
    name_cause(a, story(kind, outlets=outlets), T0)
    assert a.reason == text and a.cause is grade(story(kind, outlets=outlets))
    assert a.story_id == "s" and a.dedupe_key == key
    assert bool(a.sources) is quotable(story(kind))  # no link to a listicle beside a move


def test_claude_found_no_catalyst() -> None:
    a = ladder_row("No clear catalyst found in recent news.", ReasonStatus.NO_CATALYST)
    name_cause(a, story(E.GOV_ACTION, outlets=BOTH), T0 + 61 * M)
    assert a.cause is Cause.NONE and a.reason == "No clear cause found." and not a.sources


def test_a_news_row_keeps_its_own_words() -> None:
    a = ladder_row("H")
    a.ladder_level = None
    name_cause(a, story(E.GOV_ACTION, outlets=BOTH), T0)
    assert a.reason == "H" and a.cause is None


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], Cause.LIKELY),
        (["denial"], Cause.POSSIBLE),
        (["about_other"], Cause.POSSIBLE),
        (["unsure"], Cause.POSSIBLE),
    ],
)
def test_a_story_in_doubt_is_at_most_possible(flags: list[str], expected: Cause) -> None:
    s = story(E.EXEC_EXIT, outlets=BOTH)
    s.flags = flags
    assert grade(s) is expected


def test_a_listicle_does_not_hide_the_overnight_cause() -> None:
    since = T0 - timedelta(hours=18)
    miss = story(E.EARNINGS, outlets=BOTH, first_seen=since + M)
    listicle, analyst = at(E.OPINION, 20), at(E.ANALYST, 20)
    verdicts = {s.id: judge(s, settings()) for s in (miss, listicle, analyst)}

    def choose(*stories: Story) -> Story | None:
        return Decider.attached_story(
            "NVDA", T0 + 30 * M, stories, heavy_since=since, verdicts=verdicts
        )

    assert choose(miss, listicle) is miss
    assert choose(miss, analyst) is miss  # a "possible" of this hour does not beat it
    sure = at(E.SECURITY_INCIDENT, 20, BOTH)
    verdicts[sure.id] = judge(sure, settings())
    assert choose(miss, sure) is sure  # a confirmed one does
    assert choose(listicle) is listicle
