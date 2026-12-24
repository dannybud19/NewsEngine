"""News score, heavy, critical, novelty and the enrichment candidate rule (ARCH 10.1)
[O-13, O-14, O-23, O-33, O-42, research 03 section 5.1].

::

    N        = 10 * S * confidence * novelty * (0.7 + 0.3 * V)          range 0..100
    heavy    = N >= heavy_news (55)
    critical = type.critical and heavy and confidence >= 0.9 and novelty == 1
               and (has_primary_source or tier1_outlets_in_window >= 2)
    novelty  = 1.0 new story | 0.3 follows a same-type story from the last 7 days
               | 0.5 EARNINGS follow-up (a later earnings story, after the first hour)
    enrichment candidate = S >= 7 and N >= 40                               [O-42]

A story in doubt (a denial, or news that may be another company's) keeps its N, so the digest
still shows it, but is never heavy or critical: neither may interrupt [O-83]. It does not
count as the earlier story in ``novelty`` either, so a supplier's forecast cut on Monday
cannot mute the company's own on Thursday.

Inputs come only from the Story (filled by the clusterer through ``count_outlets()``, O-23):
``weighted_outlets_30m`` gives V, ``has_primary_source`` and ``tier1_outlets_30m`` confirm,
``confidence`` is the classifier's confidence for the story type (headline 0.85, snippet 0.6,
hedged x0.7), raised to 0.95 when a primary source is present. Pure functions, no clock.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from newsengine.classify.rules import (
    DOUBT_FLAGS,
    OWN_FEED_FLAG,
    QUESTIONED_FLAG,
    RAISED_FLAG,
)
from newsengine.config import Settings
from newsengine.models import Story
from newsengine.news.outlets import velocity
from newsengine.taxonomy import PRIMARY_CONFIDENCE, SPEC, EventType, TypeSpec

DEFAULT_CONFIDENCE = 0.85  # a headline rule match, when the clusterer has no value yet
CORROBORATED_CONFIDENCE = 0.9  # two major newsrooms, unhedged headline match
NOVELTY_NEW = 1.0
NOVELTY_FOLLOW_UP = 0.3
NOVELTY_EARNINGS_FOLLOW_UP = 0.5
FOLLOW_UP_LOOKBACK = timedelta(days=7)
EARNINGS_FIRST_HOUR = timedelta(hours=1)


def in_doubt(story: Story) -> bool:
    """A denial, or news that may be about another company [O-83]."""
    return not DOUBT_FLAGS.isdisjoint(story.flags)


def _no_precedent(other: Story, story: Story) -> bool:
    """Nothing was reported yet that ``story`` could repeat: the earlier one was in doubt
    [O-83], or Claude questioned it or gave it its type, which must never mute what the rules
    themselves see [O-96]."""
    return (
        (in_doubt(other) and not in_doubt(story))
        or QUESTIONED_FLAG in other.flags
        or (RAISED_FLAG in other.flags and RAISED_FLAG not in story.flags)
    )


def story_confidence(story: Story, min_tier1: int = 2) -> float:
    """Type confidence of the story (research 03 s5.1):

    - at least 0.95 when a primary source confirms it (filing, company IR, PR wire)
    - at least 0.9 when ``min_tier1`` (2) major newsrooms carried an unhedged headline match
      (>= 0.85) inside the 30 min window: two independent newsrooms confirm the type the way
      a filing does. A hedged rumour (0.85 x 0.7) is never lifted. This is what lets an
      aggregator-seeded GOV_ACTION become critical once enrichment finds Reuters and
      Bloomberg (O-42, ARCH 10.4 required test).
    """
    conf = story.confidence if story.confidence is not None else DEFAULT_CONFIDENCE
    if story.has_primary_source:
        conf = max(conf, PRIMARY_CONFIDENCE)
    elif story.tier1_outlets_30m >= min_tier1 and conf >= DEFAULT_CONFIDENCE:
        conf = max(conf, CORROBORATED_CONFIDENCE)
    return conf


def novelty(story: Story, history: Sequence[Story] = ()) -> float:
    """1.0 for a new story; 0.3 when it follows a same-type story of the same ticker first
    seen in the 7 days before it; 0.5 for an EARNINGS follow-up first seen more than an hour
    after the earlier earnings story (inside the first hour the clusterer joins them).

    "Follows" means the clusterer linked them (``story.follows``) or, for singleton types,
    any earlier same-type story of the ticker in ``history``."""
    spec = SPEC[story.event_type]
    for other in history:
        if other.id == story.id or other.ticker.upper() != story.ticker.upper():
            continue
        if other.event_type is not story.event_type:
            continue
        if _no_precedent(other, story):
            continue
        gap = story.first_seen - other.first_seen
        if not timedelta(0) < gap <= FOLLOW_UP_LOOKBACK:
            continue
        if other.id != story.follows and not spec.singleton:
            continue
        if story.event_type is EventType.EARNINGS:
            if gap > EARNINGS_FIRST_HOUR:
                return NOVELTY_EARNINGS_FOLLOW_UP
            continue
        return NOVELTY_FOLLOW_UP
    return min(NOVELTY_NEW, story.novelty)


def news_score(
    story: Story,
    spec: TypeSpec | None = None,
    *,
    novelty_value: float | None = None,
    velocity_k: float = 2.0,
    min_tier1: int = 2,
) -> float:
    """``N = 10 * S * confidence * novelty * (0.7 + 0.3 * V)``."""
    spec = spec or SPEC[story.event_type]
    nov = story.novelty if novelty_value is None else novelty_value
    v = velocity(story.weighted_outlets_30m, velocity_k)
    return 10.0 * spec.severity * story_confidence(story, min_tier1) * nov * (0.7 + 0.3 * v)


def is_heavy(n: float, cfg: Settings) -> bool:
    return n >= cfg.scoring.heavy_news


def is_critical(
    story: Story, n: float, cfg: Settings, *, novelty_value: float | None = None
) -> bool:
    """A confirmation rule, not a higher N bar (research 03 s5.1)."""
    nov = story.novelty if novelty_value is None else novelty_value
    return (
        SPEC[story.event_type].critical
        and is_heavy(n, cfg)
        and story_confidence(story, cfg.scoring.critical_min_tier1_outlets)
        >= cfg.scoring.critical_min_confidence
        and nov >= NOVELTY_NEW
        and (
            story.has_primary_source
            or story.tier1_outlets_30m >= cfg.scoring.critical_min_tier1_outlets
        )
    )


def is_enrichment_candidate(story: Story, n: float, cfg: Settings) -> bool:
    """``S >= 7 and N >= 40``: an aggregator-only seed of a heavy type can still become heavy
    once real outlets are found [O-42]."""
    return (
        SPEC[story.event_type].severity >= cfg.scoring.enrich_min_severity
        and n >= cfg.scoring.enrich_min_score
    )


@dataclass(frozen=True)
class NewsVerdict:
    """Everything the Decider needs about one story, computed once per evaluation."""

    n: float
    novelty: float
    confidence: float
    heavy: bool
    critical: bool
    enrich: bool


def judge(story: Story, cfg: Settings, history: Sequence[Story] = ()) -> NewsVerdict:
    nov = novelty(story, history)
    tier1 = cfg.scoring.critical_min_tier1_outlets
    n = news_score(story, novelty_value=nov, velocity_k=cfg.scoring.velocity_k, min_tier1=tier1)
    if RAISED_FLAG in story.flags and nov > 0:  # a better type may be a repeat, never silent
        n = max(n, min(n / nov, cfg.scoring.digest_news))
    # one newsroom, or a press release anybody can pay for, plus Claude's word never
    # interrupts, not even with a small price move
    confirmed = OWN_FEED_FLAG in story.flags or story.tier1_outlets_30m >= tier1
    sure = not in_doubt(story) and (confirmed or RAISED_FLAG not in story.flags)
    return NewsVerdict(
        n=n,
        novelty=nov,
        confidence=story_confidence(story, tier1),
        heavy=sure and is_heavy(n, cfg),
        critical=sure
        and QUESTIONED_FLAG not in story.flags
        and is_critical(story, n, cfg, novelty_value=nov),
        enrich=is_enrichment_candidate(story, n, cfg),
    )


PriceAt = Callable[[str, datetime], "float | None"]


def ensure_first_seen_price(story: Story, price_at: PriceAt) -> float | None:
    """Fill ``story.first_seen_price`` from the price history (``PriceBook.price_at``: last
    price at or before ``first_seen``) when it is not set yet [O-35, O-62]. P8a calls this
    on every story update; returns the value (None while no price is known)."""
    if story.first_seen_price is None:
        p = price_at(story.ticker, story.first_seen)
        if p is not None and p > 0:
            story.first_seen_price = p
    return story.first_seen_price


def move_since_news(story: Story, price: float | None) -> float | None:
    """``(price - first_seen_price) / first_seen_price * 100`` [O-35]."""
    if price is None or story.first_seen_price is None:
        return None
    return (price - story.first_seen_price) / story.first_seen_price * 100.0
