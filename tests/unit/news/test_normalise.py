"""news.normalise (BUILD_PLAN P4) [O-17 layer 1, O-32]."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.models import NewsItem, url_key_for
from newsengine.news.normalise import (
    SNIPPET_MAX,
    canonical_url,
    clean_title,
    normalise_title,
    parse_ts,
    title_key,
    to_article,
    trim_snippet,
    url_key,
)
from newsengine.taxonomy import EventType, SourceKind


def _item(clock: FakeClock, **kw: object) -> NewsItem:
    base: dict[str, object] = {
        "provider": "finnhub_news",
        "provider_id": "1",
        "url": "https://www.reuters.com/tech/nvidia-1",
        "headline": "Nvidia beats estimates",
        "published_at": clock.now(),
        "first_seen_at": clock.now(),
        "tickers": ("NVDA",),
    }
    base.update(kw)
    return NewsItem(**base)  # type: ignore[arg-type]


def test_canonical_url_cases() -> None:
    assert canonical_url("http://www.reuters.com/x/") == canonical_url("https://reuters.com/x")
    assert canonical_url("http://www.reuters.com/x/") == "https://reuters.com/x"
    tracked = (
        "https://finance.yahoo.com/news/a.html?utm_source=tw&utm_medium=x&fbclid=1&gclid=2"
        "&guccounter=1&.tsrc=rss&id=123#comments"
    )
    assert canonical_url(tracked) == "https://finance.yahoo.com/news/a.html?id=123"
    assert canonical_url("https://x.com/a?b=2&a=1") == "https://x.com/a?a=1&b=2"
    # AMP forms collapse onto the normal URL
    plain = canonical_url("https://www.cnbc.com/2026/12/17/nvidia.html")
    assert canonical_url("https://amp.cnbc.com/2026/12/17/nvidia.html") == plain
    assert canonical_url("https://www.cnbc.com/2026/12/17/nvidia.html/amp/") == plain
    assert canonical_url("https://m.cnbc.com/2026/12/17/nvidia.html?amp") == plain
    assert canonical_url("https://cnbc.com/2026/12/17/nvidia.html?outputType=amp") == plain
    assert canonical_url("HTTPS://WWW.Reuters.com/X") == "https://reuters.com/X"
    assert canonical_url("reuters.com/x") == "https://reuters.com/x"
    assert url_key("http://www.reuters.com/x/") == url_key_for("https://reuters.com/x")


def test_title_prefixes_and_flags() -> None:
    norm, flags = normalise_title("UPDATE 2-Nvidia beats estimates")
    assert norm == "nvidia beats estimates"
    assert flags.is_update and not flags.is_correction
    norm, flags = normalise_title("CORRECTED-Apple shares slip (Reuters) - Yahoo Finance")
    assert flags.is_correction
    assert norm == "apple shares slip (reuters)"
    norm, _ = normalise_title("SAN FRANCISCO (Reuters) - Nvidia unveils new chip")
    assert norm == "nvidia unveils new chip"
    norm, _ = normalise_title("Nvidia (NASDAQ:NVDA) stock rises - Yahoo Finance")
    assert norm == "nvidia stock rises"
    norm, _ = normalise_title("Why $NVDA is up today | Reuters")
    assert norm == "why is up today"
    norm, flags = normalise_title("EXCLUSIVE-Microsoft weighs deal")
    assert flags.is_exclusive and norm == "microsoft weighs deal"
    # an unknown tail after a dash is part of the headline, not an outlet
    norm, _ = normalise_title("Nvidia - the chip that ate the world")
    assert norm == "nvidia - the chip that ate the world"
    assert normalise_title("ＮＶＩＤＩＡ  rallies")[0] == "nvidia rallies"  # NFKC + whitespace


def test_title_key_uses_outlet_and_day() -> None:
    d = datetime(2026, 12, 17, tzinfo=UTC).date()
    assert title_key("reuters", "a", d) != title_key("cnbc", "a", d)
    assert title_key("reuters", "a", d) == title_key("reuters", "a", d)


def test_future_timestamp_rejected(fake_clock: FakeClock) -> None:
    ahead6 = fake_clock.now() + timedelta(minutes=6)
    with capture_logs() as logs:
        assert to_article(_item(fake_clock, published_at=ahead6), fake_clock) is None
    assert any(e["event"] == "news.future_timestamp" for e in logs)
    ahead4 = fake_clock.now() + timedelta(minutes=4)
    art = to_article(_item(fake_clock, published_at=ahead4), fake_clock)
    assert art is not None and art.published_at == ahead4


def test_no_body_stored(fake_clock: FakeClock) -> None:
    body = "Nvidia reported revenue well above estimates. " * 120  # ~5,500 chars
    assert len(body) >= 5000
    art = to_article(_item(fake_clock, snippet=trim_snippet(body)), fake_clock)
    assert art is not None
    assert art.snippet is not None and len(art.snippet) <= SNIPPET_MAX
    dumped = art.model_dump()
    assert "body" not in dumped and "content" not in dumped
    assert art.raw is None
    assert body not in str(dumped)
    # to_article trims again, so even an adapter that forgot cannot store a long text
    art2 = to_article(_item(fake_clock, snippet=body), fake_clock)
    assert art2 is not None and art2.snippet is not None and len(art2.snippet) <= SNIPPET_MAX


def test_timestamp_formats() -> None:
    want = datetime(2026, 12, 17, 21, 5, 30, tzinfo=UTC)
    assert parse_ts(1797541530, "unix") == want
    assert parse_ts("1797541530") == want
    assert parse_ts(1797541530000) == want  # milliseconds
    assert parse_ts("2026-12-17T21:05:30Z", "rfc3339") == want
    assert parse_ts("2026-12-17T16:05:30-05:00") == want
    assert parse_ts("Thu, 17 Dec 2026 21:05:30 GMT", "rfc822") == want
    assert parse_ts("Thu, 17 Dec 2026 16:05:30 -0500") == want
    assert parse_ts("20261217T210530", "av") == want
    assert parse_ts("20261217T2105") == want.replace(second=0)
    for value in ("2026-12-17T21:05:30Z", "Thu, 17 Dec 2026 21:05:30 GMT", "20261217T210530"):
        assert parse_ts(value).tzinfo is UTC
    with pytest.raises(ValueError):
        parse_ts("not a time")
    with pytest.raises(ValueError):
        parse_ts("")


def test_old_on_first_sight_falls_back_to_seen_at(fake_clock: FakeClock) -> None:
    old = fake_clock.now() - timedelta(days=4)
    art = to_article(_item(fake_clock, published_at=old), fake_clock)
    assert art is not None and art.published_at == fake_clock.now()


def test_article_fields(fake_clock: FakeClock) -> None:
    item = _item(
        fake_clock,
        provider="edgar",
        provider_id="0001045810-26-000123",
        url="https://www.sec.gov/Archives/x-index.htm",
        headline="NVIDIA CORP files 8-K (2.02, 9.01)",
        outlet_label="SEC",
        source_kind=SourceKind.FILING,
        extra={"event_type": "earnings"},
    )
    art = to_article(item, fake_clock)
    assert art is not None
    assert art.id == url_key(item.url)
    assert art.provider_ids == ["edgar:0001045810-26-000123"]
    assert art.outlet_id == "sec"
    assert art.event_type is EventType.EARNINGS and art.type_confidence == 0.95
    assert art.one_line == art.title
    # no provider id: a stable one from the url key
    art2 = to_article(_item(fake_clock, provider_id=None), fake_clock)
    assert art2 is not None and art2.provider_ids[0].startswith("finnhub_news:")


def test_wire_credit_flag(fake_clock: FakeClock) -> None:
    item = _item(
        fake_clock,
        url="https://www.localpaper.com/news/nvidia",
        snippet="SANTA CLARA, Calif. (AP) \u2014 Nvidia said on Wednesday ...",
        outlet_label=None,
    )
    art = to_article(item, fake_clock)
    assert art is not None and "credit:ap" in art.flags and art.outlet_id == "localpaper.com"


def test_empty_headline_rejected(fake_clock: FakeClock) -> None:
    assert to_article(_item(fake_clock, headline="  "), fake_clock) is None


def test_amp_caches_unwrapped() -> None:
    plain = "https://cnbc.com/2026/12/17/nvidia.html"
    assert (
        canonical_url("https://www.google.com/amp/s/www.cnbc.com/2026/12/17/nvidia.html") == plain
    )
    assert (
        canonical_url(
            "https://www-cnbc-com.cdn.ampproject.org/c/s/www.cnbc.com/2026/12/17/nvidia.html"
        )
        == plain
    )
    assert (
        canonical_url(
            "https://www-cnbc-com.cdn.ampproject.org/v/s/amp.cnbc.com/2026/12/17/nvidia.html?amp_js_v=0.1&usqp=mq331AQ"
        )
        == plain  # viewer params dropped
    )
    # an ordinary google.com path is left alone
    assert canonical_url("https://www.google.com/finance/quote/NVDA:NASDAQ") == (
        "https://google.com/finance/quote/NVDA:NASDAQ"
    )


def test_genuine_amp_segment_kept() -> None:
    assert canonical_url("https://example.com/tags/amp") == "https://example.com/tags/amp"
    assert canonical_url("https://example.com/amp") == "https://example.com/amp"
    assert canonical_url("https://site.com/news/nvidia-beats-estimates/amp") == (
        "https://site.com/news/nvidia-beats-estimates"
    )
    assert canonical_url("https://site.com/story/123456/amp/") == "https://site.com/story/123456"


def test_percent_encoding_preserved_for_reserved_chars() -> None:
    assert canonical_url("https://x.com/a%2Fb") == "https://x.com/a%2Fb"
    assert canonical_url("https://x.com/a%2fb") == "https://x.com/a%2Fb"
    assert canonical_url("https://x.com/%7Euser/n%76da") == "https://x.com/~user/nvda"
    assert canonical_url("https://x.com/a b") == "https://x.com/a%20b"


def test_fractional_unix_strings() -> None:
    want = datetime(2026, 12, 17, 21, 5, 30, 500000, tzinfo=UTC)
    assert parse_ts("1797541530.5") == want
    assert parse_ts("1797541530.5", "unix") == want
    assert parse_ts(1797541530.5) == want


def test_control_and_direction_characters_are_dropped(fake_clock: FakeClock) -> None:
    """A headline is printed in a terminal and on a page: nothing in it may move the cursor,
    colour the line or reverse what is read [council B11]."""
    art = to_article(
        _item(
            fake_clock,
            headline="\x1b[31mNvidia\x1b[0m \u202ecuts\u202c\tfore\u200bcast\x07",
            snippet="\x1b]0;title\x07The \u2066chipmaker\u2069 said",
        ),
        fake_clock,
    )
    assert art is not None
    assert art.title == art.one_line == "Nvidia cuts forecast"
    assert art.snippet == "The chipmaker said"
    assert to_article(_item(fake_clock, headline="\u202e\x07"), fake_clock) is None


@pytest.mark.parametrize(
    "title",
    [
        "Nvidia cuts forecast",
        "Apple\u2019s \u201cbest\u201d quarter \u2014 up 12%",
        "L\u2019Or\u00e9al and Amazon sign \u20ac2bn deal",
        "\U0001f469\u200d\U0001f4bb Microsoft hires",
    ],
)
def test_ordinary_titles_and_ids_stay_as_they_were(title: str) -> None:
    assert clean_title(title) == title
