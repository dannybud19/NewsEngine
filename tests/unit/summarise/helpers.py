"""Builders shared by the summariser tests (no network, no key)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from newsengine.models import Session
from newsengine.summarise.base import SummaryArticle, SummaryRequest, story_version

T0 = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)


def article(
    i: int,
    title: str,
    snippet: str | None = None,
    *,
    outlets: int = 1,
    minutes_ago: int = 10,
    source: str = "reuters.com",
) -> SummaryArticle:
    return SummaryArticle(
        id=f"art{i}",
        source=source,
        published_at=T0 - timedelta(minutes=minutes_ago),
        title=title,
        snippet=snippet,
        url=f"https://example.com/{i}",
        outlets=outlets,
    )


def request(
    *articles: SummaryArticle,
    move_pct: float | None = -5.2,
    story_id: str = "story-1",
    session: Session = Session.REGULAR,
    as_of: datetime = T0,
) -> SummaryRequest:
    return SummaryRequest(
        ticker="NVDA",
        company="NVIDIA Corporation",
        move_pct=move_pct,
        from_price=136.10,
        to_price=129.02,
        window="today",
        session=session,
        as_of=as_of,
        story_id=story_id,
        story_version=story_version([a.id for a in articles]),
        articles=tuple(articles),
    )
