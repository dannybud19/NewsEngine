"""Helpers for the P6b tests: hand-made stories with outlet stats as the clusterer would set
them through ``count_outlets()`` (tier-1 = 1.0, tier-2 = 0.6, tier-3 = 0.25, primary = 0)."""

from __future__ import annotations

from datetime import datetime

from newsengine.models import Corroboration, Story
from newsengine.taxonomy import TIER_WEIGHT, EventType, SourceTier, tier_for_outlet
from tests.fakes.prices import et


def story(
    event_type: EventType,
    *,
    ticker: str = "NVDA",
    story_id: str | None = None,
    outlets: tuple[str, ...] = (),
    primary: bool = False,
    confidence: float | None = 0.85,
    first_seen: datetime | None = None,
    last_seen: datetime | None = None,
    first_seen_price: float | None = None,
    follows: str | None = None,
) -> Story:
    """A story whose ``outlets`` were all first seen inside the 30 min window."""
    first = first_seen or et(2026, 12, 17, 10, 0)
    weighted = round(sum(TIER_WEIGHT[tier_for_outlet(o)] for o in outlets), 6)
    tier1 = sum(1 for o in outlets if tier_for_outlet(o) is SourceTier.MAJOR)
    if primary or tier1 >= 2:
        corr = Corroboration.CONFIRMED
    elif len(outlets) >= 2:
        corr = Corroboration.MULTI_SOURCE
    else:
        corr = Corroboration.SINGLE_SOURCE
    sid = story_id or f"{ticker.lower()}-{event_type.value}"
    return Story(
        id=sid,
        ticker=ticker,
        event_type=event_type,
        first_seen=first,
        first_seen_price=first_seen_price,
        last_seen=last_seen or first,
        seed_article_id=f"{sid}-a1",
        headline_article_id=f"{sid}-a1",
        headline=f"{ticker} {event_type.value} headline",
        one_line=f"{ticker} {event_type.value} one line",
        article_ids=[f"{sid}-a1"],
        outlets=sorted(outlets),
        weighted_outlets_30m=weighted,
        tier1_outlets_30m=tier1,
        has_primary_source=primary,
        corroboration=corr,
        confidence=confidence,
        follows=follows,
    )

