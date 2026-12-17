"""news.outlets: outlet_key, count_outlets, corroboration (BUILD_PLAN P4) [O-23, O-38]."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from newsengine.clock import FakeClock
from newsengine.models import Article, Corroboration, NewsItem
from newsengine.news.normalise import to_article
from newsengine.news.outlets import (
    OutletCount,
    corroboration,
    count_outlets,
    outlet_id_for,
    outlet_key,
    registrable_domain,
    velocity,
)
from newsengine.taxonomy import SourceKind

T0 = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def news(
    url: str,
    label: str | None = None,
    *,
    minutes: float = 0,
    kind: SourceKind = SourceKind.NEWS,
    snippet: str | None = None,
    provider: str = "finnhub_news",
    extra: dict[str, object] | None = None,
) -> NewsItem:
    t = T0 + timedelta(minutes=minutes)
    return NewsItem(
        provider=provider,
        url=url,
        headline="Nvidia hit by new US export ban",
        snippet=snippet,
        outlet_label=label,
        published_at=t,
        first_seen_at=t,
        tickers=("NVDA",),
        source_kind=kind,
        extra=extra or {},
    )


def art(item: NewsItem) -> Article:
    clock = FakeClock(item.first_seen_at)
    a = to_article(item, clock)
    assert a is not None
    return a


def test_outlet_key_precedence() -> None:
    assert outlet_key(news("https://www.reuters.com/a")) == "reuters"
    # publisher label wins over the aggregator host
    assert outlet_key(news("https://finance.yahoo.com/news/a", "Reuters")) == "reuters"
    # aggregator label + aggregator URL: no outlet
    assert outlet_key(news("https://finnhub.io/api/news?id=1", "Yahoo")) is None
    # aggregator label, original URL behind it
    assert outlet_key(news("https://www.marketwatch.com/story/a", "Yahoo")) == "marketwatch"
    # unknown domain: registrable domain is the id
    assert outlet_key(news("https://news.localpaper.co.uk/a")) == "localpaper.co.uk"
    # unknown label with an aggregator URL: slug of the label
    assert outlet_key(news("https://finnhub.io/r/1", "TipRanks")) == "tipranks"
    # RSS <source url=...> beats the Google redirect link
    gn = news(
        "https://news.google.com/rss/articles/CBMi",
        "Times of San Diego",
        extra={"source_url": "https://timesofsandiego.com"},
    )
    assert outlet_key(gn) == "timesofsandiego.com"


def test_registrable_domain() -> None:
    assert registrable_domain("uk.finance.yahoo.com") == "yahoo.com"
    assert registrable_domain("www.bbc.co.uk") == "bbc.co.uk"
    assert registrable_domain("reuters.com") == "reuters.com"


def test_outlet_id_for_keeps_aggregator_id() -> None:
    assert outlet_id_for(news("https://finance.yahoo.com/news/a")) == "yahoo"
    assert outlet_id_for(news("https://finnhub.io/r/1", "Finnhub")) == "finnhub"


def test_reuters_scenario() -> None:
    ap_snippet = "WASHINGTON (AP) \u2014 The U.S. barred Nvidia from selling ..."
    items = [
        news("https://www.reuters.com/tech/nvidia-ban", minutes=0),
        news("https://finance.yahoo.com/news/nvidia-ban-1.html", "Reuters", minutes=2),
        news("https://www.kgw.com/article/ap-nvidia", snippet=ap_snippet, minutes=5),
        news("https://www.wral.com/story/ap-nvidia", snippet=ap_snippet, minutes=6),
        news("https://www.sfgate.com/business/ap-nvidia", snippet=ap_snippet, minutes=7),
        news("https://www.businesswire.com/news/nvidia-statement", minutes=8),
        news("https://www.cnbc.com/2026/12/17/nvidia-ban.html", minutes=10),
    ]
    count = count_outlets([art(i) for i in items], T0)
    assert count.outlets == frozenset({"reuters", "ap", "cnbc"})
    assert count.has_primary_source is True
    assert count.weighted == pytest.approx(3.0)  # Business Wire adds 0 weight [O-23]
    assert count.tier1_in_window == 3
    assert count.distinct_total == 3


def test_syndicated_of_resolves_to_original() -> None:
    original = art(news("https://apnews.com/article/nvidia"))
    copy = art(news("https://www.localpaper.com/nvidia", minutes=3))
    copy.syndicated_of = original.id
    count = count_outlets([original, copy], T0)
    assert count.outlets == frozenset({"ap"})


def test_window_30_minutes() -> None:
    items = [
        news("https://www.reuters.com/a", minutes=0),
        news("https://www.cnbc.com/a", minutes=31),
    ]
    count = count_outlets([art(i) for i in items], T0)
    assert count.distinct_total == 2
    assert "cnbc" in count.outlets
    assert count.weighted == pytest.approx(1.0)  # cnbc at +31 min is outside the window
    assert count.tier1_in_window == 1
    # an outlet seen first late, then again early, counts at its first sighting
    inside = count_outlets([art(i) for i in items], T0, window=timedelta(minutes=31))
    assert inside.weighted == pytest.approx(2.0)


def test_velocity_values() -> None:
    assert velocity(1.0) == pytest.approx(0.39, abs=0.005)
    assert velocity(2.0) == pytest.approx(0.63, abs=0.005)
    assert velocity(0.0) == 0.0
    count = count_outlets([art(news("https://www.reuters.com/a"))], T0)
    assert count.velocity == pytest.approx(0.39, abs=0.005)
    # tier weights: tier 2 = 0.6, unknown = 0.25
    mixed = count_outlets(
        [art(news("https://www.marketwatch.com/a")), art(news("https://blog.example.org/a"))],
        T0,
    )
    assert mixed.weighted == pytest.approx(0.85)


def test_aggregator_not_counted() -> None:
    items = [
        news("https://finnhub.io/api/news?id=1", "Finnhub"),
        news("https://news.google.com/rss/articles/x", "Google News"),
        news("https://www.msn.com/en-us/money/a", "MSN"),
        news("https://finance.yahoo.com/news/a", "Yahoo"),
    ]
    count = count_outlets([art(i) for i in items], T0)
    assert count.outlets == frozenset()
    assert count.weighted == 0.0
    assert not count.has_primary_source


def test_roundups_never_count() -> None:
    a = art(news("https://www.reuters.com/a"))
    a.flags = [*a.flags, "roundup"]
    assert count_outlets([a], T0).distinct_total == 0


def test_corroboration_single_source() -> None:
    one = [art(news("https://unknown-blog.net/a"))]
    assert corroboration(count_outlets(one, T0)) is Corroboration.SINGLE_SOURCE
    filing = art(
        news(
            "https://www.sec.gov/Archives/edgar/data/1045810/x-index.htm",
            "SEC",
            kind=SourceKind.FILING,
            provider="edgar",
        )
    )
    assert corroboration(count_outlets([*one, filing], T0)) is Corroboration.CONFIRMED
    two_majors = [art(news("https://www.reuters.com/a")), art(news("https://www.cnbc.com/a"))]
    assert corroboration(count_outlets(two_majors, T0)) is Corroboration.CONFIRMED
    # two distinct outlets without a tier-1 pair or a primary: multi-source, not "unconfirmed"
    two_minor = [*one, art(news("https://www.fool.com/a"))]
    result = corroboration(count_outlets(two_minor, T0))
    assert result is Corroboration.MULTI_SOURCE
    assert result is not Corroboration.SINGLE_SOURCE


def test_company_feed_is_primary() -> None:
    ir = art(
        news(
            "https://nvidianews.nvidia.com/news/x",
            kind=SourceKind.COMPANY,
            provider="ir_rss",
        )
    )
    count = count_outlets([ir], T0)
    assert count.has_primary_source and count.distinct_total == 0
    assert isinstance(count, OutletCount)
