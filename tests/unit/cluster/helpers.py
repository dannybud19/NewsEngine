"""Build real ``Article`` objects through the P4 normaliser, so titles, flags and ids match
what the clusterer sees in production."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from newsengine.clock import FakeClock
from newsengine.models import Article, NewsItem
from newsengine.news.normalise import to_article
from newsengine.taxonomy import SourceKind

T0 = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)

OUTLET_URLS = {
    "reuters": "https://www.reuters.com",
    "bloomberg": "https://www.bloomberg.com",
    "cnbc": "https://www.cnbc.com",
    "ap": "https://apnews.com",
    "wsj": "https://www.wsj.com",
    "marketwatch": "https://www.marketwatch.com",
    "fool": "https://www.fool.com",
    "benzinga": "https://www.benzinga.com",
    "businesswire": "https://www.businesswire.com",
    "sec": "https://www.sec.gov",
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80]


def make_article(
    headline: str,
    tickers: str | Sequence[str] = "NVDA",
    at: datetime = T0,
    *,
    outlet: str = "reuters",
    snippet: str | None = None,
    source_kind: SourceKind = SourceKind.NEWS,
    event_type: str | None = None,
    url: str | None = None,
    seen_after: timedelta = timedelta(0),
) -> Article:
    syms = (tickers,) if isinstance(tickers, str) else tuple(tickers)
    base = OUTLET_URLS.get(outlet, f"https://{outlet}.example.com")
    link = url or f"{base}/{_slug(headline)}-{at.strftime('%Y%m%d%H%M')}"
    extra = {"event_type": event_type} if event_type else {}
    item = NewsItem(
        provider="test",
        provider_id=_slug(link)[-60:],
        url=link,
        headline=headline,
        snippet=snippet,
        outlet_label=outlet,
        published_at=at,
        first_seen_at=at + seen_after,
        tickers=syms,
        source_kind=source_kind,
        extra=extra,
    )
    art = to_article(item, FakeClock(at + seen_after + timedelta(minutes=1)))
    assert art is not None
    return art
