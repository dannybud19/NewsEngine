"""News score, heavy, critical, novelty (BUILD_PLAN P6b, research 03 section 5.1) [O-13, O-23]."""

from __future__ import annotations

from datetime import timedelta

import pytest

from newsengine.models import Story
from newsengine.scoring.score import (
    ensure_first_seen_price,
    in_doubt,
    is_critical,
    is_enrichment_candidate,
    is_heavy,
    judge,
    move_since_news,
    news_score,
    novelty,
    story_confidence,
)
from newsengine.taxonomy import EventType
from tests.fakes.scenarios import settings
from tests.fakes.stories import story

CFG = settings()
E = EventType


def n_of(s: Story) -> float:
    return news_score(s)


def test_worked_examples() -> None:
    # NVDA export ban: 8-K + Reuters, Bloomberg, CNBC in 10 min. Tier 0 adds no weight
    # (O-23): W = 3.0, V = 0.78 -> N about 80
    ban = story(E.GOV_ACTION, outlets=("reuters", "bloomberg", "cnbc"), primary=True)
    n = n_of(ban)
    assert n == pytest.approx(79.8, abs=0.1)
    assert is_heavy(n, CFG) and is_critical(ban, n, CFG)

    # MSFT quarterly results: 8-K + broad pickup -> heavy, never critical (scheduled)
    msft = story(
        E.EARNINGS,
        ticker="MSFT",
        outlets=("reuters", "bloomberg", "cnbc", "wsj", "marketwatch"),
        primary=True,
    )
    n = n_of(msft)
    assert n >= 55 and is_heavy(n, CFG)
    assert not is_critical(msft, n, CFG)

    # GOOGL "reportedly in talks", Bloomberg only: hedged confidence 0.85 x 0.7 ~ 0.6
    talks = story(E.MA_ACQUIRER, ticker="GOOGL", outlets=("bloomberg",), confidence=0.595)
    assert n_of(talks) < 30

    # AMZN downgrade at a major bank, 3 outlets (V about 0.63) -> N about 30, digest
    down = story(E.ANALYST, ticker="AMZN", outlets=("reuters", "marketwatch", "fool"))
    n = n_of(down)
    assert n == pytest.approx(30, abs=1.5)
    assert not is_heavy(n, CFG)

    # 8-K EARNINGS alone: 10 x 8 x 0.95 x 0.7 = 53.2, just under heavy (O-16 digests it)
    alone = story(E.EARNINGS, ticker="MSFT", primary=True)
    n = n_of(alone)
    assert n == pytest.approx(53.2)
    assert not is_heavy(n, CFG)

    # "3 reasons to buy NVDA" scores zero
    assert n_of(story(E.OPINION, outlets=("fool",))) == 0


def test_critical_requires_confirmation() -> None:
    outlets = ("reuters", "marketwatch", "fortune")
    headline_only = story(E.GOV_ACTION, outlets=outlets, confidence=0.85)
    n = n_of(headline_only)
    assert is_heavy(n, CFG)
    assert not is_critical(headline_only, n, CFG)  # confidence 0.85 < 0.9, one newsroom
    with_8k = story(E.GOV_ACTION, outlets=outlets, primary=True)
    assert story_confidence(with_8k) == pytest.approx(0.95)
    assert is_critical(with_8k, n_of(with_8k), CFG)


def test_two_newsrooms_confirm_but_never_a_rumour() -> None:
    both = story(E.GOV_ACTION, outlets=("reuters", "bloomberg"), confidence=0.85)
    assert story_confidence(both) == pytest.approx(0.9)
    assert is_critical(both, n_of(both), CFG)
    rumour = story(E.TAKEOVER_TARGET, outlets=("reuters", "bloomberg"), confidence=0.595)
    assert story_confidence(rumour) == pytest.approx(0.595)
    assert not is_critical(rumour, n_of(rumour), CFG)


def test_critical_needs_primary_or_two_tier1() -> None:
    one = story(E.TAKEOVER_TARGET, outlets=("reuters", "marketwatch"), confidence=0.95)
    assert is_heavy(n_of(one), CFG)
    assert not is_critical(one, n_of(one), CFG)
    two = story(E.TAKEOVER_TARGET, outlets=("reuters", "bloomberg"), confidence=0.95)
    assert is_critical(two, n_of(two), CFG)


def test_critical_needs_novelty_one() -> None:
    first = story(E.GUIDANCE, story_id="g1", primary=True)
    later = story(
        E.GUIDANCE,
        story_id="g2",
        primary=True,
        outlets=("reuters", "bloomberg", "cnbc"),
        first_seen=first.first_seen + timedelta(days=2),
        follows="g1",
    )
    v = judge(later, CFG, [first, later])
    assert v.novelty == pytest.approx(0.3)
    assert not v.critical


def test_novelty_rules() -> None:
    base = story(E.MAJOR_LEGAL, story_id="l1")
    t = base.first_seen
    linked = story(E.MAJOR_LEGAL, story_id="l2", first_seen=t + timedelta(days=1), follows="l1")
    unlinked = story(E.MAJOR_LEGAL, story_id="l3", first_seen=t + timedelta(days=1))
    old = story(E.MAJOR_LEGAL, story_id="l4", first_seen=t + timedelta(days=9), follows="l1")
    other_type = story(E.PRODUCT, story_id="p1", first_seen=t + timedelta(days=1), follows="l1")
    hist = [base, linked, unlinked, old, other_type]
    assert novelty(base, hist) == 1.0
    assert novelty(linked, hist) == pytest.approx(0.3)
    assert novelty(unlinked, hist) == 1.0  # not a singleton type and not linked
    assert novelty(old, hist) == 1.0  # more than 7 days later
    assert novelty(other_type, hist) == 1.0


def test_earnings_follow_up_novelty() -> None:
    release = story(E.EARNINGS, ticker="MSFT", story_id="e1", primary=True)
    t = release.first_seen
    call = story(E.EARNINGS, ticker="MSFT", story_id="e2", first_seen=t + timedelta(hours=3))
    quick = story(E.EARNINGS, ticker="MSFT", story_id="e3", first_seen=t + timedelta(minutes=30))
    assert novelty(call, [release, call]) == pytest.approx(0.5)
    assert novelty(quick, [release, quick]) == 1.0
    assert news_score(call, novelty_value=0.5) == pytest.approx(news_score(call) * 0.5)


def test_enrichment_candidate_rule() -> None:
    # GOV_ACTION seen only through an aggregator: 9 x 0.85 x 0.7 = 53.6 (O-42)
    agg = story(E.GOV_ACTION)
    assert n_of(agg) == pytest.approx(53.55)
    assert is_enrichment_candidate(agg, n_of(agg), CFG)
    exit_ = story(E.EXEC_EXIT)  # 47.6
    assert is_enrichment_candidate(exit_, n_of(exit_), CFG)
    product = story(E.PRODUCT, outlets=("reuters", "bloomberg", "cnbc", "wsj"))
    assert not is_enrichment_candidate(product, n_of(product), CFG)  # S = 3
    weak = story(E.MAJOR_LEGAL, confidence=0.6)  # 7 x 0.6 x 0.7 = 29.4
    assert not is_enrichment_candidate(weak, n_of(weak), CFG)


def test_first_seen_price_and_move_since_news() -> None:
    s = story(E.GOV_ACTION)
    assert move_since_news(s, 101.0) is None
    calls: list[str] = []

    def price_at(ticker: str, t: object) -> float | None:
        calls.append(ticker)
        return 100.0

    assert ensure_first_seen_price(s, price_at) == 100.0
    assert ensure_first_seen_price(s, lambda *_: 50.0) == 100.0  # never overwritten
    assert calls == ["NVDA"]
    assert move_since_news(s, 101.6) == pytest.approx(1.6)
    empty = story(E.GOV_ACTION)
    assert ensure_first_seen_price(empty, lambda *_: None) is None


@pytest.mark.parametrize("flag", ["denial", "about_other"])
def test_doubt_is_digested_never_pushed(flag: str) -> None:
    """[O-83] N stays, so the digest shows it; heavy and critical go, so nothing interrupts."""
    sure = story(E.GUIDANCE, outlets=("reuters", "bloomberg"), primary=True)
    v = judge(sure, CFG)
    assert v.heavy and v.critical
    doubt = sure.model_copy(update={"flags": [flag]})
    d = judge(doubt, CFG)
    assert in_doubt(doubt) and not d.heavy and not d.critical
    assert d.n == v.n >= CFG.scoring.digest_news


def test_a_story_in_doubt_does_not_mute_the_real_one() -> None:
    """CoreWeave's forecast cut on Monday, Nvidia's own on Thursday: the second is news."""
    late = story(E.GUIDANCE, outlets=("reuters", "bloomberg"))
    early = late.model_copy(
        update={"id": "st_other", "first_seen": late.first_seen - timedelta(days=3)}
    )
    assert novelty(late, [early]) == 0.3
    assert novelty(late, [early.model_copy(update={"flags": ["about_other"]})]) == 1.0
