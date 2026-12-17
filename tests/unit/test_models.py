from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    BarRes,
    BusEvent,
    Corroboration,
    Digest,
    DigestReason,
    Direction,
    LatestPrice,
    PriceBar,
    PriceQuote,
    ReferenceType,
    Session,
    Story,
    Tier,
    ny_date,
    provider_key,
    title_key_for,
    url_key_for,
)
from newsengine.taxonomy import EventType

T = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
DAY = date(2026, 12, 17)


def quote(**kw: Any) -> PriceQuote:
    base: dict[str, Any] = dict(
        ticker="NVDA",
        price=142.0,
        prev_close=136.0,
        observed_at=T,
        fetched_at=T,
        source="finnhub",
        session=Session.REGULAR,
    )
    base.update(kw)
    return PriceQuote(**base)


def alert_kwargs(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        id="a1",
        tier=Tier.INTERRUPT,
        kind=AlertKind.PRICE_ONLY,
        tickers=["NVDA"],
        session_day=DAY,
        ladder_level=4,
        direction=Direction.UP,
        move_pct=4.2,
        ref_price=136.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        price=141.7,
        session=Session.REGULAR,
        reason="NVDA up 4.2% with no news found yet",
        created_at=T,
        updated_at=T,
    )
    base.update(kw)
    return base


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError, match="naive"):
        quote(observed_at=datetime(2026, 12, 17, 14, 0))  # noqa: DTZ001


def test_aware_datetime_normalised_to_utc() -> None:
    ny = timezone(timedelta(hours=-5))
    q = quote(observed_at=datetime(2026, 12, 17, 9, 30, tzinfo=ny))
    assert q.observed_at == datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    assert q.observed_at.utcoffset() == timedelta(0)


def test_quote_is_frozen_and_price_positive() -> None:
    q = quote()
    with pytest.raises(ValidationError):
        q.price = 1.0  # type: ignore[misc]
    with pytest.raises(ValidationError):
        quote(price=0)


def test_alert_reference_fields_required() -> None:
    for missing in ("ref_price", "reference_type"):
        kw = alert_kwargs()
        del kw[missing]
        with pytest.raises(ValidationError, match=missing):
            Alert(**kw)
    a = Alert(**alert_kwargs())
    assert a.reference_type is ReferenceType.PREV_REGULAR_CLOSE


def test_alert_o35_news_reference_fields() -> None:
    a = Alert(
        **alert_kwargs(
            kind=AlertKind.EARLY_MOVE,
            story_id="s1",
            ladder_level=None,
            move_pct=1.2,
            move_since_news_pct=1.6,
            news_ref_price=139.5,
            news_ref_time=T - timedelta(minutes=10),
            corroboration=Corroboration.CONFIRMED,
        )
    )
    assert a.move_since_news_pct == 1.6
    assert a.ref_price == 136.0 and a.news_ref_price == 139.5
    # price and time go together
    with pytest.raises(ValidationError, match="O-35"):
        Alert(**alert_kwargs(news_ref_price=139.5))


def test_alert_needs_tickers_and_key_material() -> None:
    with pytest.raises(ValidationError):
        Alert(**alert_kwargs(tickers=[]))
    with pytest.raises(ValidationError, match="dedupe"):
        Alert(**alert_kwargs(ladder_level=None))
    with pytest.raises(ValidationError, match="market_wide"):
        Alert(**alert_kwargs(kind=AlertKind.MARKET_WIDE, direction=None))


def test_dedupe_key_shapes() -> None:
    price = Alert(**alert_kwargs())
    assert price.dedupe_key == "price_only|NVDA|ladder:4|up|arm:0|2026-12-17"
    # same step, direction, arm and day = same key, even with a different id, time or move
    again = Alert(**alert_kwargs(id="a2", move_pct=4.6, created_at=T + timedelta(hours=1)))
    assert again.dedupe_key == price.dedupe_key
    assert Alert(**alert_kwargs(ladder_level=7)).dedupe_key != price.dedupe_key
    assert Alert(**alert_kwargs(session_day=date(2026, 12, 18))).dedupe_key != price.dedupe_key
    # O-51: a re-armed step (arm 1) or the other direction is a new alert
    assert Alert(**alert_kwargs(arm=1)).dedupe_key != price.dedupe_key
    assert Alert(**alert_kwargs(direction=Direction.DOWN)).dedupe_key != price.dedupe_key
    with pytest.raises(ValidationError, match="O-51"):
        Alert(**alert_kwargs(direction=None))

    story = Alert(**alert_kwargs(kind=AlertKind.NEWS_AND_MOVE, story_id="s9", ladder_level=None))
    assert story.dedupe_key == "news_and_move|s9|interrupt"  # O-52
    # O-52: the same story the next (pre-market) session day is still the same alert
    next_day = Alert(
        **alert_kwargs(
            kind=AlertKind.NEWS_AND_MOVE,
            story_id="s9",
            ladder_level=None,
            session_day=date(2026, 12, 18),
            created_at=T + timedelta(hours=14),
        )
    )
    assert next_day.dedupe_key == story.dedupe_key
    digest_row = Alert(
        **alert_kwargs(
            kind=AlertKind.NEWS_AND_MOVE, story_id="s9", ladder_level=None, tier=Tier.DIGEST
        )
    )
    assert digest_row.dedupe_key != story.dedupe_key

    mw = Alert(
        **alert_kwargs(
            kind=AlertKind.MARKET_WIDE,
            tickers=["NVDA", "AAPL", "MSFT"],
            ladder_level=None,
            direction=Direction.DOWN,
            window_start=T,
        )
    )
    assert mw.dedupe_key == "market_wide|mw|down|2026-12-17T14:30Z|2026-12-17"


def test_unconfirmed_label() -> None:
    a = Alert(
        **alert_kwargs(
            kind=AlertKind.CRITICAL_NEWS,
            story_id="s1",
            corroboration=Corroboration.SINGLE_SOURCE,
        )
    )
    assert a.unconfirmed
    assert not Alert(**alert_kwargs()).unconfirmed


def test_article_id_is_url_key_and_title_key() -> None:
    a = Article(
        canonical_url="https://reuters.com/x",
        outlet_id="reuters",
        title="Nvidia jumps",
        title_norm="nvidia jumps",
        one_line="Nvidia jumps",
        published_at=T,
        seen_at=T,
        tickers=["NVDA"],
    )
    assert a.id == a.url_key == url_key_for("https://reuters.com/x")
    assert a.title_key == title_key_for("reuters", "nvidia jumps", DAY)
    assert a.url == a.canonical_url and a.headline == a.title
    with pytest.raises(ValidationError):
        a.published_at = datetime(2026, 12, 17)  # noqa: DTZ001


def test_title_key_uses_new_york_date() -> None:
    # 19:30 ET on 17 Dec is 00:30 UTC on 18 Dec: the key must use 17 Dec
    evening = datetime(2026, 12, 18, 0, 30, tzinfo=UTC)
    a = Article(
        canonical_url="https://cnbc.com/x",
        outlet_id="cnbc",
        title="t",
        title_norm="t",
        one_line="t",
        published_at=evening,
        seen_at=evening,
    )
    assert ny_date(evening) == DAY
    assert a.title_key == title_key_for("cnbc", "t", DAY)


def test_provider_ids_are_namespaced() -> None:
    assert provider_key("finnhub", "123") == "finnhub:123"
    with pytest.raises(ValueError):
        provider_key("a:b", "1")
    base: dict[str, Any] = dict(
        canonical_url="https://x.com/y",
        outlet_id="x",
        title="t",
        title_norm="t",
        one_line="t",
        published_at=T,
        seen_at=T,
    )
    assert Article(**base, provider_ids=["finnhub:123"]).provider_ids == ["finnhub:123"]
    for bad in ("123", ":123", "finnhub:"):
        with pytest.raises(ValidationError, match="namespaced"):
            Article(**base, provider_ids=[bad])


def test_story_defaults_single_source() -> None:
    s = Story(
        id="s1",
        ticker="NVDA",
        event_type=EventType.GOV_ACTION,
        first_seen=T,
        last_seen=T,
        seed_article_id="a",
        headline_article_id="a",
        headline="h",
        one_line="o",
    )
    assert s.corroboration is Corroboration.SINGLE_SOURCE


def test_bar_id_and_other_models() -> None:
    bar = PriceBar(symbol="NVDA", res=BarRes.M5, t=T, o=1, h=2, l=1, c=2)
    assert bar.bar_id == "NVDA|5m|2026-12-17T14:30:00Z"
    lp = LatestPrice(symbol="NVDA", price=1.0, as_of=T, source="f", session=Session.CLOSED)
    assert lp.stale is False
    with pytest.raises(ValidationError):
        BusEvent(seq=0, type="x", ts=T)
    d = Digest(id="d", created_at=T, window_from=T, window_to=T, reason=DigestReason.WAKE)
    assert d.items == []
