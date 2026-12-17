"""The Store contract (ARCH 14.2). Runs against every backend in ``conftest.BACKENDS``."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    BarRes,
    Digest,
    DigestReason,
    Direction,
    IngestState,
    LatestPrice,
    PriceBar,
    PriceTick,
    ReferenceType,
    Session,
    SourceRef,
    Story,
    StoryStatus,
    Tier,
    title_key_for,
    url_key_for,
)
from newsengine.store import FOREVER_FIELDS, Store
from newsengine.taxonomy import EventType

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)
DAY = date(2026, 12, 17)


def article(n: int, ticker: str = "NVDA", *, age_h: float = 1.0, **kw: Any) -> Article:
    base: dict[str, Any] = dict(
        canonical_url=f"https://reuters.com/a{n}",
        provider_ids=[f"finnhub:{n}"],
        outlet_id="reuters",
        title=f"Headline {n}",
        title_norm=f"headline {n}",
        snippet=f"snippet {n}",
        one_line=f"One line {n}",
        published_at=NOW - timedelta(hours=age_h),
        seen_at=NOW - timedelta(hours=age_h),
        tickers=[ticker],
    )
    base.update(kw)
    return Article(**base)


def story(n: int, ticker: str = "NVDA", *, age_h: float = 1.0, **kw: Any) -> Story:
    base: dict[str, Any] = dict(
        id=f"s{n}",
        ticker=ticker,
        event_type=EventType.EARNINGS,
        first_seen=NOW - timedelta(hours=age_h + 1),
        last_seen=NOW - timedelta(hours=age_h),
        seed_article_id="a",
        headline_article_id="a",
        headline=f"Story {n}",
        one_line=f"Story one line {n}",
        sources=[SourceRef(url=f"https://reuters.com/s{n}", headline=f"Story {n}")],
        summary="longer summary",
    )
    base.update(kw)
    return Story(**base)


def alert(n: int, **kw: Any) -> Alert:
    base: dict[str, Any] = dict(
        id=f"al{n}",
        seq=n,
        tier=Tier.INTERRUPT,
        kind=AlertKind.NEWS_AND_MOVE,
        tickers=["NVDA"],
        story_id=f"s{n}",
        session_day=DAY,
        move_pct=4.5,
        ref_price=136.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        session=Session.REGULAR,
        reason=f"reason {n}",
        url=f"https://reuters.com/al{n}",
        gate_trace=["ladder:4"],
        created_at=NOW + timedelta(minutes=n),
        updated_at=NOW + timedelta(minutes=n),
    )
    base.update(kw)
    return Alert(**base)


def latest(sym: str, price: float = 100.0) -> LatestPrice:
    return LatestPrice(symbol=sym, price=price, as_of=NOW, source="finnhub", session=Session.PRE)


# ------------------------------------------------------------------ lifecycle and prices


async def test_ping_and_protocol(store: Store) -> None:
    assert isinstance(store, Store)
    assert await store.ping() is True


async def test_latest_roundtrip(store: Store) -> None:
    assert await store.latest("NVDA") is None
    await store.set_latest(latest("NVDA", 140.0))
    await store.set_latest(latest("AAPL", 250.0))
    await store.set_latest(latest("NVDA", 141.0))  # upsert
    got = await store.latest("NVDA")
    assert got is not None and got.price == 141.0
    assert [p.symbol for p in await store.all_latest()] == ["AAPL", "NVDA"]


async def test_ticks_and_bars_roundtrip(store: Store) -> None:
    ticks = [
        PriceTick(
            ts=NOW + timedelta(seconds=s),
            symbol="NVDA",
            source="f",
            price=100 + s,
            session=Session.REGULAR,
        )
        for s in (60, 0, 30)
    ]
    await store.add_ticks(ticks)
    got = await store.ticks("NVDA", NOW, NOW + timedelta(seconds=30))
    assert [t.price for t in got] == [100, 130]
    bar = PriceBar(symbol="NVDA", res=BarRes.M1, t=NOW, o=1, h=2, l=1, c=2)
    await store.upsert_bars([bar, bar.model_copy(update={"c": 1.5})])
    bars = await store.bars("NVDA", "1m", NOW, NOW)
    assert len(bars) == 1 and bars[0].c == 1.5
    assert await store.bars("NVDA", "5m", NOW, NOW) == []


# ------------------------------------------------------------------ news


async def test_upsert_article_returns_new_flag(store: Store) -> None:
    a = article(1)
    assert await store.upsert_article(a) is True
    assert await store.upsert_article(a.model_copy(update={"snippet": "changed"})) is False
    got = await store.find_exact(None, a.url_key, "nope")
    assert got is not None and got.id == a.id == url_key_for(a.canonical_url)
    assert got.snippet == "changed"


async def test_find_exact_by_each_key(store: Store) -> None:
    a = article(1)
    await store.upsert_article(a)
    by_pid = await store.find_exact("finnhub:1", "x", "y")
    by_url = await store.find_exact(None, a.url_key, "y")
    by_title = await store.find_exact("other:9", "x", title_key_for("reuters", "headline 1", DAY))
    assert by_pid is not None and by_url is not None and by_title is not None
    assert by_pid.id == by_url.id == by_title.id == a.id
    assert await store.find_exact("finnhub:2", "x", "y") is None
    # ids are namespaced per provider: massive's "1" is not finnhub's "1"
    assert await store.find_exact("massive:1", "x", "y") is None
    with pytest.raises(ValueError, match="namespaced"):
        await store.find_exact("1", "x", "y")


async def test_returned_models_are_copies(store: Store) -> None:
    a = article(1)
    await store.upsert_article(a)
    a.snippet = "mutated after write"
    got = await store.find_exact(None, a.url_key, "")
    assert got is not None and got.snippet == "snippet 1"
    got.snippet = "mutated after read"
    again = await store.find_exact(None, a.url_key, "")
    assert again is not None and again.snippet == "snippet 1"


async def test_recent_articles_filters_ticker_and_time(store: Store) -> None:
    for a in (article(1, age_h=3), article(2, age_h=1), article(3, "AAPL"), article(4, age_h=30)):
        await store.upsert_article(a)
    got = await store.recent_articles("NVDA", NOW - timedelta(hours=24))
    assert [a.title for a in got] == ["Headline 1", "Headline 2"]


async def test_similar_filters_ticker_and_time(store: Store) -> None:
    since = NOW - timedelta(hours=24)
    docs = [
        article(1, embedding=[1.0, 0.0, 0.0]),
        article(2, embedding=[0.8, 0.6, 0.0]),
        article(3, embedding=[0.0, 1.0, 0.0]),
        article(4, "AAPL", embedding=[1.0, 0.0, 0.0]),
        article(5, age_h=48, embedding=[1.0, 0.0, 0.0]),
        article(6),  # no embedding
    ]
    for d in docs:
        await store.upsert_article(d)
    got = await store.similar("NVDA", [1.0, 0.0, 0.0], since, k=10)
    assert [a.title for a, _ in got] == ["Headline 1", "Headline 2", "Headline 3"]
    scores = [s for _, s in got]
    assert scores == sorted(scores, reverse=True)
    assert scores[0] == pytest.approx(1.0) and scores[1] == pytest.approx(0.8)
    top2 = await store.similar("NVDA", [1.0, 0.0, 0.0], since, k=2)
    assert [a.title for a, _ in top2] == ["Headline 1", "Headline 2"]
    for bad in ([0.0, 0.0, 0.0], [float("nan"), 1.0, 0.0], [float("inf"), 0.0, 0.0]):
        with pytest.raises(ValueError):
            await store.similar("NVDA", bad, since)
    assert await store.similar("MSFT", [1.0, 0.0, 0.0], since) == []


async def test_stories_active_and_listing(store: Store) -> None:
    await store.upsert_story(story(1, age_h=1))
    await store.upsert_story(story(2, age_h=2, status=StoryStatus.CLOSED))
    await store.upsert_story(story(3, "AAPL", age_h=0.5))
    await store.upsert_story(story(4, age_h=50))
    since = NOW - timedelta(hours=24)
    assert [s.id for s in await store.active_stories("NVDA", since)] == ["s1"]
    assert [s.id for s in await store.stories(since)] == ["s3", "s1", "s2"]
    assert [s.id for s in await store.stories(since, ticker="NVDA")] == ["s1", "s2"]
    assert [s.id for s in await store.stories(since, limit=1)] == ["s3"]
    got = await store.get_story("s2")
    assert got is not None and got.status is StoryStatus.CLOSED
    assert await store.get_story("nope") is None


# ------------------------------------------------------------------ alerts and digests


async def test_add_alert_dedupe(store: Store) -> None:
    a = alert(1)
    assert await store.add_alert(a) is True
    dup = alert(1, id="other-id", seq=99, reason="re-pushed after restart")
    assert dup.dedupe_key == a.dedupe_key
    assert await store.add_alert(dup) is False
    assert [x.id for x in await store.alerts()] == ["al1"]


async def test_ladder_rearm_same_day_is_a_new_alert(store: Store) -> None:
    """O-51: 4% alert, move falls under 3% (re-arm), 4% again the same day: accepted."""
    first = alert(
        1, kind=AlertKind.PRICE_ONLY, story_id=None, ladder_level=4, direction=Direction.UP
    )
    assert await store.add_alert(first) is True
    repeat = alert(
        2, kind=AlertKind.PRICE_ONLY, story_id=None, ladder_level=4, direction=Direction.UP
    )
    assert await store.add_alert(repeat) is False  # same arm: duplicate
    rearmed = alert(
        3, kind=AlertKind.PRICE_ONLY, story_id=None, ladder_level=4, direction=Direction.UP, arm=1
    )
    assert await store.add_alert(rearmed) is True
    other_way = alert(
        4, kind=AlertKind.PRICE_ONLY, story_id=None, ladder_level=4, direction=Direction.DOWN, arm=1
    )
    assert await store.add_alert(other_way) is True


async def test_story_alert_spanning_sessions_dedupes(store: Store) -> None:
    """O-52: earnings story alerted after-hours is not re-pushed in the next pre-market."""
    after_hours = alert(1, story_id="earn-msft", session_day=DAY, session=Session.POST)
    pre_market = alert(
        2,
        story_id="earn-msft",
        session_day=date(2026, 12, 18),
        session=Session.PRE,
        created_at=NOW + timedelta(hours=14),
        updated_at=NOW + timedelta(hours=14),
    )
    assert after_hours.dedupe_key == pre_market.dedupe_key
    assert await store.add_alert(after_hours) is True
    assert await store.add_alert(pre_market) is False


async def test_update_alert_patches_reason(store: Store) -> None:
    a = alert(1)
    await store.add_alert(a)
    a.reason = "patched by summariser"
    await store.update_alert(a)
    [got] = await store.alerts()
    assert got.reason == "patched by summariser"


async def test_alerts_after_seq_pagination(store: Store) -> None:
    for n in range(1, 8):
        await store.add_alert(alert(n))
    page1 = await store.alerts(after_seq=0, limit=3)
    assert [a.seq for a in page1] == [1, 2, 3]
    page2 = await store.alerts(after_seq=page1[-1].seq, limit=3)
    assert [a.seq for a in page2] == [4, 5, 6]
    page3 = await store.alerts(after_seq=page2[-1].seq, limit=3)
    assert [a.seq for a in page3] == [7]
    assert await store.alerts(after_seq=7) == []


async def test_alerts_filters_symbol_since_and_tiers(store: Store) -> None:
    await store.add_alert(alert(1))
    await store.add_alert(alert(2, tickers=["AAPL"]))
    await store.add_alert(alert(3, tier=Tier.DIGEST))
    await store.add_alert(alert(4, tier=Tier.DIGEST_PRIORITY, is_backfill=True))
    assert [a.id for a in await store.alerts(symbol="AAPL")] == ["al2"]
    assert [a.id for a in await store.alerts(symbol="aapl")] == ["al2"]
    assert [a.id for a in await store.alerts(since=NOW + timedelta(minutes=3))] == ["al3", "al4"]
    digest_tiers = await store.alerts(tiers=[Tier.DIGEST, Tier.DIGEST_PRIORITY])
    assert [a.id for a in digest_tiers] == ["al3", "al4"]
    assert [a.id for a in await store.alerts(tiers={Tier.INTERRUPT}, symbol="NVDA")] == ["al1"]


async def test_alerts_on_session_day_rebuilds_gate_state(store: Store) -> None:
    await store.add_alert(alert(1))
    await store.add_alert(alert(2, session_day=date(2026, 12, 16)))
    price_only = alert(
        3,
        kind=AlertKind.PRICE_ONLY,
        story_id=None,
        ladder_level=4,
        direction=Direction.UP,
        tier=Tier.INTERRUPT,
    )
    await store.add_alert(price_only)
    today = await store.alerts_on(DAY)
    assert [a.id for a in today] == ["al1", "al3"]
    # what the gates need after a restart: the ladder step already used today
    assert {a.ladder_level for a in today if a.kind is AlertKind.PRICE_ONLY} == {4}


async def test_digest_roundtrip(store: Store) -> None:
    assert await store.latest_digest() is None
    for h in (1, 3, 2):
        await store.add_digest(
            Digest(
                id=f"d{h}",
                created_at=NOW + timedelta(hours=h),
                window_from=NOW,
                window_to=NOW + timedelta(hours=h),
                reason=DigestReason.WORK_START,
            )
        )
    got = await store.latest_digest()
    assert got is not None and got.id == "d3"


async def test_ingest_state_roundtrip(store: Store) -> None:
    assert await store.get_ingest_state("news:finnhub") is None
    st = IngestState(key="news:finnhub", watermark=NOW, consecutive_failures=2)
    await store.set_ingest_state(st)
    assert await store.get_ingest_state("news:finnhub") == st


# ------------------------------------------------------------------ retention


async def test_compact_unsets_fields_keeps_forever_fields(store: Store) -> None:
    old = article(1, age_h=24 * 20, embedding=[1.0, 0.0])
    fresh = article(2, age_h=1, embedding=[1.0, 0.0])
    await store.upsert_article(old)
    await store.upsert_article(fresh)
    n = await store.compact("articles", 0, 1, NOW - timedelta(days=14), ["snippet", "embedding"])
    assert n == 1
    got = await store.find_exact(None, old.url_key, "")
    assert got is not None
    assert got.snippet is None and got.embedding is None and got.tier == 1
    assert got.url == old.canonical_url
    assert got.headline == "Headline 1"
    assert got.one_line == "One line 1"
    kept = await store.find_exact(None, fresh.url_key, "")
    assert kept is not None and kept.snippet == "snippet 2" and kept.tier == 0
    # idempotent: already at tier 1, nothing left at tier 0 that is old enough
    assert await store.compact("articles", 0, 1, NOW - timedelta(days=14), ["snippet"]) == 0


async def test_compact_stories_and_alerts(store: Store) -> None:
    await store.upsert_story(story(1, age_h=24 * 40))
    await store.add_alert(alert(1, created_at=NOW - timedelta(days=40)))
    cutoff = NOW - timedelta(days=31)
    assert await store.compact("stories", 0, 2, cutoff, ["summary", "article_ids"]) == 1
    s = await store.get_story("s1")
    assert s is not None and s.summary is None and s.tier == 2 and s.sources
    assert await store.compact("alerts", 0, 1, cutoff, ["gate_trace"]) == 1
    [a] = await store.alerts()
    assert a.gate_trace == [] and a.tier_retention == 1 and a.url and a.reason


@pytest.mark.parametrize(
    "field",
    [
        "story_id",
        "ladder_level",
        "arm",
        "direction",
        "window_start",
        "session_day",
        "news_ref_price",
        "news_ref_time",
        "kind",
        "tier",
    ],
)
async def test_compact_never_unsets_alert_key_fields(store: Store, field: str) -> None:
    await store.add_alert(alert(1, created_at=NOW - timedelta(days=40)))
    with pytest.raises(ValueError):
        await store.compact("alerts", 0, 1, NOW - timedelta(days=31), [field])
    [a] = await store.alerts()
    assert a.story_id == "s1" and a.tier_retention == 0


async def test_alert_still_updatable_and_deduped_after_compact(store: Store) -> None:
    a = alert(1, created_at=NOW - timedelta(days=40))
    await store.add_alert(a)
    assert await store.compact("alerts", 0, 1, NOW - timedelta(days=31), ["gate_trace"]) == 1
    [got] = await store.alerts()
    got.reason = "patched later"
    await store.update_alert(got)
    assert await store.add_alert(alert(1, id="dup")) is False
    [again] = await store.alerts()
    assert again.reason == "patched later" and again.tier_retention == 1


@pytest.mark.parametrize("kind", sorted(FOREVER_FIELDS))
async def test_compact_refuses_forever_fields(store: Store, kind: str) -> None:
    field = sorted(FOREVER_FIELDS[kind])[0]
    with pytest.raises(ValueError):
        await store.compact(kind, 0, 1, NOW, [field])


async def test_compact_rejects_bad_input(store: Store) -> None:
    with pytest.raises(ValueError):
        await store.compact("prices", 0, 1, NOW, [])
    with pytest.raises(ValueError):
        await store.compact("articles", 0, 1, NOW, ["no_such_field"])
    with pytest.raises(ValueError):
        await store.compact("articles", 0, 1, NOW, ["outlet_id"])  # required field


async def test_expire_emulates_ttl(store: Store) -> None:
    old_tick = PriceTick(
        ts=NOW - timedelta(days=15), symbol="NVDA", source="f", price=1, session=Session.REGULAR
    )
    new_tick = PriceTick(
        ts=NOW - timedelta(days=13), symbol="NVDA", source="f", price=2, session=Session.REGULAR
    )
    await store.add_ticks([old_tick, new_tick])
    expired_bar = PriceBar(
        symbol="NVDA",
        res=BarRes.M1,
        t=NOW - timedelta(days=15),
        o=1,
        h=1,
        l=1,
        c=1,
        expire_at=NOW - timedelta(days=1),
    )
    live_bar = PriceBar(
        symbol="NVDA",
        res=BarRes.M5,
        t=NOW - timedelta(days=15),
        o=1,
        h=1,
        l=1,
        c=1,
        expire_at=NOW + timedelta(days=16),
    )
    daily_bar = PriceBar(
        symbol="NVDA", res=BarRes.D1, t=NOW - timedelta(days=900), o=1, h=1, l=1, c=1
    )
    await store.upsert_bars([expired_bar, live_bar, daily_bar])
    await store.add_digest(
        Digest(
            id="old",
            created_at=NOW - timedelta(days=400),
            window_from=NOW,
            window_to=NOW,
            reason=DigestReason.WAKE,
            expire_at=NOW - timedelta(days=35),
        )
    )
    removed = await store.expire(NOW)
    assert removed == 3
    span = (NOW - timedelta(days=1000), NOW)
    assert [t.price for t in await store.ticks("NVDA", *span)] == [2]
    assert await store.bars("NVDA", "1m", *span) == []
    assert len(await store.bars("NVDA", "5m", *span)) == 1
    assert len(await store.bars("NVDA", "1d", *span)) == 1  # no expire_at: kept forever
    assert await store.latest_digest() is None
    assert await store.expire(NOW) == 0


# ------------------------------------------------------------------ P9b additions


async def test_update_alert_merges_delivered_never_clears(store: Store) -> None:
    """O-67: a stale copy without a mark never clears it; the earliest time of a mark wins."""
    a = alert(1)
    await store.add_alert(a)
    digested = a.model_copy(deep=True)
    digested.delivered = {"digest": NOW + timedelta(hours=1)}
    await store.update_alert(digested)
    stale = a.model_copy(deep=True)  # still has no marks, as the gates' copy would
    stale.reason = "late summary"
    stale.delivered = {"push": NOW + timedelta(hours=2)}
    await store.update_alert(stale)
    later = a.model_copy(deep=True)
    later.reason = "late summary"
    later.delivered = {"digest": NOW + timedelta(hours=5)}  # never moves a mark later
    await store.update_alert(later)
    [got] = await store.alerts()
    assert got.reason == "late summary"
    assert got.delivered == {
        "digest": NOW + timedelta(hours=1),
        "push": NOW + timedelta(hours=2),
    }


async def test_update_alert_unknown_raises(store: Store) -> None:
    with pytest.raises(KeyError):
        await store.update_alert(alert(9))


async def test_same_tick_twice_is_one_tick(store: Store) -> None:
    """Outbox replays may write a tick again; reads see it once (P9b idempotent drain)."""
    tick = PriceTick(ts=NOW, symbol="NVDA", source="f", price=101, session=Session.REGULAR)
    await store.add_ticks([tick])
    await store.add_ticks([tick])
    assert [t.price for t in await store.ticks("NVDA", NOW, NOW)] == [101]


async def test_similar_same_candidates_across_backends(store: Store) -> None:
    """O-22: every backend returns the same ids in the same order as InMemoryStore."""
    from newsengine.store import InMemoryStore

    reference = InMemoryStore()
    since = NOW - timedelta(hours=24)
    vectors = [
        [0.9, 0.1, 0.0, 0.2],
        [0.1, 0.9, 0.3, 0.0],
        [0.7, 0.7, 0.0, 0.1],
        [0.2, 0.1, 0.9, 0.4],
        [0.5, 0.4, 0.3, 0.6],
        [0.0, 0.0, 0.1, 1.0],
    ]
    docs = [article(n, embedding=v) for n, v in enumerate(vectors)]
    docs.append(article(50, "AAPL", embedding=vectors[0]))
    docs.append(article(51, age_h=40, embedding=vectors[0]))
    for d in docs:
        await store.upsert_article(d)
        await reference.upsert_article(d)
    for q in ([1.0, 0.0, 0.0, 0.0], [0.3, 0.3, 0.3, 0.3], [0.0, 1.0, 0.2, 0.0]):
        want = await reference.similar("NVDA", q, since, k=4)
        got = await store.similar("NVDA", q, since, k=4)
        assert_same_candidates(got, want, await reference.similar("NVDA", q, since, k=100))


def assert_same_candidates(
    got: list[tuple[Article, float]],
    want: list[tuple[Article, float]],
    every: list[tuple[Article, float]],
    eps: float = 1e-5,
) -> None:
    """Same ids in the same order, except that ids whose float64 scores are within ``eps``
    may swap (Mongo stores float32 vectors, so near-ties can reorder) [review 8]."""
    ref = {a.id: s for a, s in every}
    assert len(got) == len(want)
    assert [s for _, s in got] == pytest.approx([s for _, s in want], abs=eps)
    for (g, _), (w, ws) in zip(got, want, strict=True):
        assert g.id == w.id or abs(ref[g.id] - ws) <= eps, (g.id, w.id)


def test_same_candidates_tolerates_float32_near_ties() -> None:
    a, b, c = (article(n) for n in (1, 2, 3))
    want = [(a, 0.9000001), (b, 0.9000000)]
    every = [*want, (c, 0.5)]
    assert_same_candidates([(b, 0.9000000), (a, 0.9000001)], want, every)
    with pytest.raises(AssertionError):
        assert_same_candidates([(a, 0.9), (c, 0.9)], want, every)
