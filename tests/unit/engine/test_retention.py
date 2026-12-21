"""Retention job: rollups, T0..T5 compaction, TTL (BUILD_PLAN P9b, ARCH 15) [D-12, O-38]."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.engine.retention import TIER_AGES, TIER_FIELDS, RetentionJob
from newsengine.localdb import LocalDB
from newsengine.market.calendar import StaticCalendar
from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    BarRes,
    PriceTick,
    ReferenceType,
    Session,
    SourceRef,
    Story,
    Tier,
)
from newsengine.store.base import check_compact
from newsengine.store.durable import DurableStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from newsengine.taxonomy import EventType
from tests.fakes.fake_mongo import FakeMongo

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)  # Wednesday, US regular session


def article(n: int, at: datetime) -> Article:
    return Article(
        canonical_url=f"https://reuters.com/a{n}",
        provider_ids=[f"finnhub:{n}"],
        outlet_id="reuters",
        title=f"Headline {n}",
        title_norm=f"headline {n}",
        one_line=f"One line {n}",
        snippet="snippet",
        published_at=at,
        seen_at=at,
        tickers=["NVDA"],
        embedding=[1.0, 0.0],
        raw={"x": 1},
    )


def story(n: int, at: datetime) -> Story:
    return Story(
        id=f"s{n}",
        ticker="NVDA",
        event_type=EventType.EARNINGS,
        first_seen=at,
        last_seen=at,
        seed_article_id="a",
        headline_article_id="a",
        headline=f"Story {n}",
        one_line="one line",
        sources=[SourceRef(url="https://reuters.com/s", headline="Story")],
        article_ids=["a"],
        summary="summary",
        centroid=[1.0, 0.0],
    )


def alert(n: int, at: datetime) -> Alert:
    return Alert(
        id=f"al{n}",
        seq=n,
        tier=Tier.INTERRUPT,
        kind=AlertKind.NEWS_AND_MOVE,
        tickers=["NVDA"],
        story_id=f"s{n}",
        session_day=at.date(),
        ref_price=100.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        session=Session.REGULAR,
        reason="reason",
        url="https://reuters.com/al",
        gate_trace=["x"],
        delivered={"push": at},
        score=50.0,
        created_at=at,
        updated_at=at,
    )


def job(store: Any, clock: FakeClock) -> RetentionJob:
    return RetentionJob(store, clock, StaticCalendar(), ["NVDA"])


def test_tier_table_never_touches_forever_fields() -> None:
    for kind, tiers in TIER_FIELDS.items():
        assert sorted(tiers) == [1, 2, 3, 4, 5]
        for fields in tiers.values():
            check_compact(kind, fields)  # raises on a forever, unknown or required field
    assert [TIER_AGES[t].days for t in sorted(TIER_AGES)] == [14, 31, 92, 183, 365]


async def _forever_fields_present(store: Any) -> None:
    [a] = await store.recent_articles("NVDA", T0 - timedelta(days=1))
    assert a.url and a.headline and a.one_line
    [s] = await store.stories(T0 - timedelta(days=1))
    assert s.headline and s.one_line and s.sources and s.sources[0].url
    [al] = await store.alerts()
    assert al.url and al.reason and al.sources == []


@pytest.mark.parametrize("backend", ["memory", "mongo_fake"])
async def test_tiers_over_twelve_months(backend: str) -> None:
    """D-12: advancing 13 months in daily steps, each row walks T0 -> T5 and keeps its URL,
    headline and one-liner at every step."""
    clock = FakeClock(T0)
    store: Any = (
        InMemoryStore()
        if backend == "memory"
        else MongoStore("mongodb://fake", "newsengine", client_factory=FakeMongo())
    )
    await store.init()
    await store.upsert_article(article(1, T0))
    await store.upsert_story(story(1, T0))
    await store.add_alert(alert(1, T0))
    j = job(store, clock)
    seen: list[int] = []
    for _ in range(400):
        clock.advance(86400)
        await j.run(clock.now())
        await _forever_fields_present(store)
        [a] = await store.recent_articles("NVDA", T0 - timedelta(days=1))
        seen.append(a.tier)
    assert sorted(set(seen)) == [0, 1, 2, 3, 4, 5]
    assert seen[13] == 0 and seen[14] == 1  # older than 14 days: T1 from day 15
    [a] = await store.recent_articles("NVDA", T0 - timedelta(days=1))
    assert a.snippet is None and a.embedding is None and a.raw is None and a.provider_ids == []
    [s] = await store.stories(T0 - timedelta(days=1))
    assert s.tier == 5 and s.summary is None and s.article_ids == [] and s.centroid is None
    [al] = await store.alerts()
    assert al.tier_retention == 5 and al.gate_trace == [] and al.delivered == {}
    assert al.score is None and al.story_id == "s1"


async def test_one_run_moves_an_old_row_all_the_way() -> None:
    """After a long time off, one run moves a 13-month-old row straight to T5."""
    clock = FakeClock(T0 + timedelta(days=400))
    store = InMemoryStore()
    await store.upsert_article(article(1, T0))
    report = await job(store, clock).run(clock.now())
    assert report.compacted["articles"] == 5
    [a] = await store.recent_articles("NVDA", T0 - timedelta(days=1))
    assert a.tier == 5


def ticks_for(day: datetime, minutes: int) -> list[PriceTick]:
    return [
        PriceTick(
            ts=day + timedelta(minutes=m, seconds=s),
            symbol="NVDA",
            source="f",
            price=100 + m * 0.01 + s * 0.001,
            session=Session.REGULAR,
        )
        for m in range(minutes)
        for s in (0, 30)
    ]


@pytest.mark.slow
async def test_rollups_before_expiry() -> None:
    """1m bars exist for every tick before ticks expire (14 d); 5m before 1m expire; 1h before
    5m expire; 1d is kept forever."""
    clock = FakeClock(T0)
    store = InMemoryStore()
    j = job(store, clock)
    day = T0
    await store.add_ticks(ticks_for(day, 120))  # 15:00 to 17:00 UTC, 240 ticks
    for _ in range(4 * 24 * 60):  # 60 days of 15-minute runs
        clock.advance(15 * 60)
        await j.run(clock.now())
    span = (T0 - timedelta(days=1), clock.now())
    assert await store.ticks("NVDA", *span) == []  # ticks expired at 14 days
    assert await store.bars("NVDA", "1m", *span) == []  # 1m expired at 14 days
    assert await store.bars("NVDA", "5m", *span) == []  # 5m expired at 31 days
    hourly = await store.bars("NVDA", "1h", *span)  # 1h lives 92 days: still here at 60
    assert [b.n for b in hourly] == [120, 120] and hourly[0].o == 100
    [daily] = await store.bars("NVDA", "1d", *span)
    assert daily.n == 240 and daily.expire_at is None
    assert daily.l == 100 and daily.h == pytest.approx(100 + 119 * 0.01 + 0.03)


async def test_rollup_chain_while_data_is_fresh() -> None:
    clock = FakeClock(T0)
    store = InMemoryStore()
    j = job(store, clock)
    await store.add_ticks(ticks_for(T0, 10))
    clock.advance(20 * 60)
    report = await j.run(clock.now())
    assert report.bars == {"1m": 10, "5m": 2, "1h": 1, "1d": 1}
    one = await store.bars("NVDA", "1m", T0, clock.now())
    assert len(one) == 10 and all(b.n == 2 for b in one)


async def test_job_idempotent() -> None:
    clock = FakeClock(T0 + timedelta(days=40))
    store = InMemoryStore()
    await store.add_ticks(ticks_for(T0 + timedelta(days=40) - timedelta(hours=1), 30))
    await store.upsert_article(article(1, T0))
    await store.upsert_story(story(1, T0))
    await store.add_alert(alert(1, T0))
    j = job(store, clock)
    await j.run(clock.now())
    snap1 = (
        await store.recent_articles("NVDA", T0 - timedelta(days=1)),
        await store.stories(T0 - timedelta(days=1)),
        await store.alerts(),
        await store.bars("NVDA", "1m", T0, clock.now()),
        await store.bars("NVDA", "1d", T0, clock.now()),
    )
    second = await j.run(clock.now())
    assert second.compacted == {"articles": 0, "stories": 0, "alerts": 0}
    snap2 = (
        await store.recent_articles("NVDA", T0 - timedelta(days=1)),
        await store.stories(T0 - timedelta(days=1)),
        await store.alerts(),
        await store.bars("NVDA", "1m", T0, clock.now()),
        await store.bars("NVDA", "1d", T0, clock.now()),
    )
    assert snap1 == snap2


async def test_run_record_and_durable_store() -> None:
    """Through the outbox: compaction steps and the run record reach Mongo when drained."""
    fake = FakeMongo()
    clock = FakeClock(T0 + timedelta(days=20))
    db = LocalDB(":memory:")
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
    store = DurableStore(remote, InMemoryStore(), db, clock)
    await store.init()
    await store.upsert_article(article(1, T0))
    await job(store, clock).run(clock.now())
    await store.drain()
    assert len(fake.db()["retention_runs"].docs) == 1
    [doc] = fake.db()["articles"].docs.values()
    assert doc["tier"] == 1 and "snippet" not in doc and doc["url"] and doc["headline"]
    db.close()


async def test_d1_rollup_skips_non_trading_days() -> None:
    sat = datetime(2026, 12, 19, 15, 0, tzinfo=UTC)
    clock = FakeClock(sat)
    store = InMemoryStore()
    await store.add_ticks(ticks_for(sat, 5))
    clock.advance(30 * 60)
    report = await job(store, clock).run(clock.now())
    assert report.bars["1m"] == 5 and report.bars["1d"] == 0
    assert date(2026, 12, 19).weekday() == 5
    assert BarRes.D1.value == "1d"


async def test_watermark_waits_for_mongo() -> None:
    """Review 6: while Mongo is behind, no rollup is built from partial (hot-only) reads and
    the watermark stays; it moves once the bars are in Mongo."""
    fake = FakeMongo()
    clock = FakeClock(T0)
    db = LocalDB(":memory:")
    store = DurableStore(
        MongoStore("mongodb://fake", "newsengine", client_factory=fake), InMemoryStore(), db, clock
    )
    await store.init()
    await store.add_ticks(ticks_for(T0, 10))
    clock.advance(20 * 60)
    fake.down = True
    await store.drain()  # Mongo down: degraded
    j = job(store, clock)
    report = await j.run(clock.now())
    assert report.bars == {"1m": 0, "5m": 0, "1h": 0, "1d": 0}
    assert await store.hot.get_ingest_state("retention:rollup:1m") is None
    fake.down = False
    await store.drain()
    report = await j.run(clock.now())
    assert report.bars["1m"] == 10
    st = await store.get_ingest_state("retention:rollup:1m")
    assert st is not None and st.watermark == clock.now()
    assert len([d for d in fake.db()["price_bars"].docs.values() if d["res"] == "1m"]) == 10
    db.close()


@pytest.mark.parametrize("age", [14, 3])
@pytest.mark.parametrize("record", [True, False])
async def test_engine_prunes_only_expired_raw_recordings(
    tmp_path: Path, age: int, record: bool
) -> None:
    from tests.fakes.market import FakeMarket, engine_settings, make_engine

    clock = FakeClock(T0)
    root = tmp_path / "recordings"
    cutoff = T0.date() - timedelta(days=age)
    expired = root / (cutoff - timedelta(days=1)).isoformat()
    keep = root / cutoff.isoformat()
    for folder in (expired, keep, root / "fixture-day"):
        folder.mkdir(parents=True)
        (folder / "edgar.jsonl").touch()
    (expired / "alpaca.jsonl.gz").touch()
    (expired / "summaries.jsonl").touch()
    old = root / (T0.date() - TIER_AGES[4] - timedelta(days=1)).isoformat()
    old.mkdir()
    (old / "summaries.jsonl").touch()
    (expired / "notes.txt").touch()
    (root / "2020-01-01").symlink_to(keep, target_is_directory=True)
    cfg = engine_settings(
        app={"record": record, "recordings_dir": str(root)},
        retention={} if age == 14 else {"recordings_days": age},
    )
    eng = make_engine(clock, FakeMarket(clock), cfg=cfg, state_dir=tmp_path / "state")
    await eng.start()
    await clock.run_until(T0 + timedelta(minutes=1))
    assert sorted(p.name for p in expired.iterdir()) == ["notes.txt", "summaries.jsonl"]
    assert (root / "fixture-day" / "edgar.jsonl").exists()
    assert (keep / "edgar.jsonl").exists()
    assert not old.exists()
    await eng.stop()


async def test_state_dir_does_not_prune_repository_recordings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.fakes.market import FakeMarket, make_engine

    # Reproduce the repository layout entirely under tmp_path.
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "data" / "recordings"
    files = []
    for day in ("2025-03-01", "2026-06-01", "2026-11-20", "2026-12-10", "2026-12-18"):
        folder = root / day
        folder.mkdir(parents=True)
        for name in ("finnhub.jsonl.gz", "summaries.jsonl"):
            path = folder / name
            path.write_bytes(b"owner recording")
            files.append(path)
    clock = FakeClock(datetime(2026, 12, 17, 15, tzinfo=UTC))
    eng = make_engine(clock, FakeMarket(clock), state_dir=tmp_path / "state")
    await eng.start()
    await clock.run_until(clock.now() + timedelta(minutes=1))
    await eng.stop()
    assert all(path.is_file() and path.read_bytes() == b"owner recording" for path in files)


# ------------------------------------------------------------ O-74: the T3 rule
def _backend(name: str, clock: FakeClock) -> Any:
    if name == "memory":
        return InMemoryStore()
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=FakeMongo())
    if name == "mongo_fake":
        return remote
    return DurableStore(remote, InMemoryStore(), LocalDB(":memory:"), clock)


@pytest.mark.parametrize("backend", ["memory", "mongo_fake", "durable"])
async def test_non_alerted_story_drops_summary_at_t3(backend: str) -> None:
    """O-74 / ARCH 15: at T3 (92 days) a story without an alert row loses its Claude summary;
    an alerted one keeps it until T4 (183 days). "Alerted" comes from the alert rows.
    URL, headline and one_line survive for both."""
    clock = FakeClock(T0)
    store = _backend(backend, clock)
    await store.init()
    await store.upsert_story(story(1, T0))  # alert al1 points at s1
    await store.upsert_story(story(2, T0))  # never alerted
    await store.add_alert(alert(1, T0))
    assert (await store.get_story("s1")).alerted_tier is None  # never set: not the source
    j = job(store, clock)

    async def rows() -> dict[str, Any]:
        src = store
        if backend == "durable":
            await store.drain()
            src = store.remote  # what Mongo holds once the outbox drained
        return {i: await src.get_story(i) for i in ("s1", "s2")}

    for day, tier, alerted_summary, plain_summary in (
        (91, 2, "summary", "summary"),
        (93, 3, "summary", None),
        (184, 4, None, None),
    ):
        clock.advance((T0 + timedelta(days=day) - clock.now()).total_seconds())
        await j.run(clock.now())
        got = await rows()
        assert {s.tier for s in got.values()} == {tier}, day
        assert got["s1"].summary == alerted_summary, day
        assert got["s2"].summary == plain_summary, day
        for s in got.values():
            assert s.headline and s.one_line == "one line" and s.sources[0].url
            if tier >= 3:
                assert s.weighted_outlets_30m == Story.model_fields["weighted_outlets_30m"].default


async def test_skip_alerted_is_for_stories_only() -> None:
    store = InMemoryStore()
    with pytest.raises(ValueError, match="skip_alerted"):
        await store.compact("articles", 2, 3, T0, [], skip_alerted=True)
    with pytest.raises(ValueError, match="skip_alerted"):
        check_compact("alerts", [], skip_alerted=True)
