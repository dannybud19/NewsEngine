"""No duplicate alerts after a restart, after a wake, or across the overnight reset (P8a)
[O-38, O-41, ARCH 10.3 seams]."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import asynccontextmanager
from datetime import timedelta
from itertools import permutations
from pathlib import Path

import pytest

from newsengine.api.views import Views
from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.models import (
    AlertKind,
    Corroboration,
    NewsItem,
    ReferenceType,
    Session,
    Tier,
    url_key_for,
)
from newsengine.store.durable import DurableStore, StoreMode
from newsengine.store.ingest import FUTURE_REJECTS_KEY, parse_rejects
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from newsengine.taxonomy import EventType
from tests.fakes import fixture_day
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, engine_settings, et, make_engine, uk
from tests.fakes.prices import quote
from tests.fakes.scenarios import cand
from tests.unit.cluster.helpers import make_article

DAY = (2026, 12, 16)


def _market(clock: FakeClock) -> FakeMarket:
    m = FakeMarket(clock)
    m.set_move("NVDA", et(*DAY, 9, 0), 0.2)
    m.set_move("NVDA", et(*DAY, 9, 57), 4.5)  # crosses 4% just before 15:00 UK
    return m


@pytest.mark.parametrize("durable", ["store", "event_log"])
async def test_restart_mid_session_no_new_interrupt(tmp_path: Path, durable: str) -> None:
    """4% alert at 15:00 UK, crash before the next snapshot write, restart at 15:20 UK with
    the move at 4.5%: zero new alert events. ``store``: the store survived (Mongo, P9b);
    ``event_log``: only the SQLite event log survived (serve mode today)."""
    clock = FakeClock(et(*DAY, 9, 50))
    store, log = InMemoryStore(), MemoryEventLog()
    eng = make_engine(clock, _market(clock), store=store, state_dir=tmp_path, event_log=log)
    await eng.start()
    await clock.run_until(et(*DAY, 9, 56, 40))  # a snapshot is written every 30 s
    snap = tmp_path / "last_known.json"
    shutil.copy(snap, tmp_path / "before.json")
    await clock.run_until(uk(*DAY, 15, 3))
    first = await bus_events(eng, "alert")
    assert len(first) == 1 and first[0].payload["tickers"] == ["NVDA"]
    assert uk(*DAY, 14, 59) <= first[0].ts <= uk(*DAY, 15, 1)
    # crash: children die, nothing is saved, the snapshot on disk predates the alert
    await eng.supervisor.stop()
    eng.localdb.close()  # the process is gone
    shutil.copy(tmp_path / "before.json", snap)
    seq_before = log.last_seq()

    clock2 = FakeClock(uk(*DAY, 15, 20))
    store2 = store if durable == "store" else InMemoryStore()
    log2 = MemoryEventLog() if durable == "store" else log
    eng2 = make_engine(clock2, _market(clock2), store=store2, state_dir=tmp_path, event_log=log2)
    await eng2.start()
    # before the first poll the gates already know the 4% step fired (rebuilt from the
    # stored rows, or from the rows put back from the event log) [O-38]
    key = first[0].payload["id"]
    assert any(a.id == key for a in eng2.gates.alerts.values())
    assert any(lvl == 4 for lvl, _, _ in eng2.gates.ladders["NVDA"].fired)
    await clock2.run_until(uk(*DAY, 15, 35))
    assert eng2.book.state("NVDA").move_day == pytest.approx(4.5)
    new = [e for e in await bus_events(eng2, "alert") if e.seq > seq_before or durable == "store"]
    assert new == []
    rows = [a for a in await store2.alerts(limit=100) if a.tier is Tier.INTERRUPT]
    assert len(rows) == 1
    await eng2.stop()


async def test_wake_with_persisting_move_no_refire() -> None:
    """4% alert at 15:00 UK, the lid closes for an hour, wake with the move at 4.6%."""
    clock = FakeClock(et(*DAY, 9, 50))
    market = _market(clock)
    market.set_move("NVDA", et(*DAY, 10, 30), 4.6)
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(uk(*DAY, 15, 3))
    assert len(await bus_events(eng, "alert")) == 1
    clock.advance(3600, sleep_gap=True)
    await clock.run_until(clock.now() + timedelta(minutes=10))
    assert len(eng.heartbeat.wakes) == 1
    assert eng.book.state("NVDA").move_day == pytest.approx(4.6)
    assert len(await bus_events(eng, "alert")) == 1  # still just the one from 15:00
    assert await bus_events(eng, "alert_deferred") == []
    await eng.stop()


@pytest.mark.slow
async def test_earnings_after_hours_into_premarket() -> None:
    """Fixture day MSFT: ``alert_deferred`` at 21:3x UK, one digest item at 09:00 UK, no
    interrupt at 04:00 ET with +6% pre-market against the pre-earnings close [O-41]."""
    run = await fixture_day.cached_day()
    msft = [e for e in run.events if e.type.startswith("alert") and "MSFT" in e.payload["tickers"]]
    deferred = [e for e in msft if e.type == "alert_deferred"]
    assert len(deferred) == 1
    d = deferred[0].payload
    assert d["kind"] == AlertKind.NEWS_AND_MOVE.value and d["deferred"] is True
    assert uk(*DAY, 21, 30) <= deferred[0].ts <= uk(*DAY, 21, 45)
    assert d["story_id"] is not None and d["extended"] is True
    # day 2: the digest at 09:00 UK carries the earnings once, on top
    assert len(run.digests) == 1
    dg = run.digests[0]
    assert dg.created_at == uk(2026, 12, 17, 9, 0) and dg.reason.value == "work_start"
    story_items = [i for i in dg.items if i.story_id == d["story_id"]]
    assert len(story_items) == 1 and dg.items[0].story_id == d["story_id"]
    # ... and nothing interrupts for MSFT afterwards, although it is +6% pre-market
    later = [e for e in msft if e.ts >= uk(2026, 12, 17, 9, 0)]
    assert [e.type for e in later if e.type in ("alert", "alert_deferred")] == []
    state = run.engine.book.state("MSFT", fixture_day.END)
    assert state.move_day == pytest.approx(6.0, abs=0.01) and state.extended


def _durable(fake: FakeMongo, db: LocalDB, clock: FakeClock) -> DurableStore:
    return DurableStore(
        MongoStore("mongodb://fake", "newsengine", client_factory=fake),
        InMemoryStore(),
        db,
        clock,
        hot_window_h=24,
        tickers=["NVDA"],
    )


def _critical(at: object) -> object:
    return cand(
        "NVDA",
        at=at,  # type: ignore[arg-type]
        move=0.4,
        level=None,
        kind=AlertKind.CRITICAL_NEWS,
        origin="news",
        story_id="s1",
        priority=1,
        corroboration=Corroboration.CONFIRMED,
        event_type="guidance_cut",
    )


@pytest.mark.parametrize("mongo", ["online", "down"])
async def test_evicted_story_alert_is_not_published_again_after_restart(
    tmp_path: Path, mongo: str
) -> None:
    """Review round 1, findings 1 and 2. A story interrupts, its alert row leaves the hot
    window, the engine restarts 27 h later with no snapshot and a new event log. The real
    gate then builds the same alert again (same key, same id). The store must refuse it and
    nothing may reach the bus: with Mongo online (after the warm-up) and with Mongo down
    (before any warm-up, from the keys kept in SQLite)."""
    fake = FakeMongo()
    clock = FakeClock(uk(*DAY, 10, 0))
    db = LocalDB(tmp_path / "outbox.sqlite3")
    store = _durable(fake, db, clock)
    eng = make_engine(clock, FakeMarket(clock), store=store, state_dir=tmp_path / "one")
    await eng.start()
    first = await eng.submit(_critical(clock.now()), clock.now())
    assert first.action == "new" and first.alert is not None
    assert first.alert.dedupe_key == "critical_news|s1|interrupt"
    assert [e.payload["id"] for e in await bus_events(eng, "alert")] == [first.alert.id]
    # Stop concurrent producers before checking the final outbox depth.
    await eng.supervisor.stop()
    await store.drain()
    assert store.outbox_depth() == 0
    clock.advance(27 * 3600)
    await store._maybe_evict()
    assert await store.hot.alerts() == []  # the row is past the hot window
    eng.localdb.close()
    db.close()  # the process is gone

    fake.server.down = mongo == "down"
    clock2 = FakeClock(uk(*DAY, 10, 0) + timedelta(hours=27))  # Thursday 13:00 UK
    db2 = LocalDB(tmp_path / "outbox.sqlite3")
    store2 = _durable(fake, db2, clock2)
    eng2 = make_engine(clock2, FakeMarket(clock2), store=store2, state_dir=tmp_path / "two")
    await eng2.start(run_children=False)
    await store2.wait_for_recovery()
    eng2._add_children()
    await eng2.supervisor.start()
    assert store2.mode is (StoreMode.DEGRADED if mongo == "down" else StoreMode.MONGO)
    assert first.alert.id not in eng2.gates.alerts  # the gates alone would let it through
    again = await eng2.submit(_critical(clock2.now()), clock2.now())
    assert again.action == "drop" and again.alert is None
    assert await bus_events(eng2, "alert", "alert_deferred", "alert_updated") == []
    queued = db2.fetch_sync("SELECT op FROM outbox WHERE collection = 'alerts'")
    assert queued == []
    await clock2.run_until(clock2.now() + timedelta(minutes=5))
    assert await bus_events(eng2, "alert", "alert_deferred") == []
    if mongo == "down":  # and it stays refused once Mongo is back and the warm-up has run
        fake.server.down = False
        await store2.drain()
        assert store2.mode is StoreMode.MONGO
        later = await eng2.submit(_critical(clock2.now()), clock2.now())
        assert later.action == "drop"
        assert await bus_events(eng2, "alert", "alert_deferred", "alert_updated") == []
    await eng2.stop()
    db2.close()


@asynccontextmanager
async def _restart(tmp_path: Path, fake: FakeMongo, clock: FakeClock, state: str, cfg=None):
    """Reopen the same outbox with a fresh process, event log and optional saved gates."""
    db = LocalDB(tmp_path / "outbox.sqlite3")
    store = _durable(fake, db, clock)
    engine = make_engine(clock, FakeMarket(clock), store=store, state_dir=tmp_path / state, cfg=cfg)
    await engine.start(run_children=False)
    await store.wait_for_recovery()
    try:
        yield engine, store
    finally:
        await engine.stop()
        await store._wait_for_rejects()
        db.close()


@pytest.mark.parametrize("sign", [-1, 1])
async def test_takeover_after_mixed_group_restart(tmp_path, sign):
    from tests.unit.engine.test_group_parity import TAKEOVER, poll_group, send_news

    clock = FakeClock(et(*DAY, 10, 0))
    cfg = engine_settings(price={"trigger_pct": 3})
    order = ("MSFT", "NVDA", "AAPL")
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    fake = FakeMongo()
    prices = dict.fromkeys(order, 100 + sign * 3.5)
    async with _restart(tmp_path, fake, clock, "state", cfg) as (engine, _):
        await poll_group(engine, clock, dict.fromkeys(order, 100), 1)
        await poll_group(engine, clock, {**prices, "AAPL": 100 + sign * 4.5}, 5)
        group, apple = await bus_events(engine, "alert")
        assert group.payload["kind"] == "market_wide"
        assert apple.payload["tickers"] == ["AAPL"] and apple.payload["ladder_level"] == 4
    async with _restart(tmp_path, fake, clock, "state", cfg) as (engine, _):
        await poll_group(engine, clock, prices, 4)
        await send_news(engine, clock, "MSFT", "Microsoft plans new product line")
        await poll_group(engine, clock, prices, 2)
        await engine.on_news([make_article(TAKEOVER, "AAPL", clock.now())])
        await poll_group(engine, clock, prices, 1)
        await engine.on_news(
            [make_article("Oracle agrees to buy Apple", "AAPL", clock.now(), outlet="bloomberg")]
        )
        [story] = engine.clusterer.stories("AAPL")
        assert story.corroboration is Corroboration.CONFIRMED
        [push] = await bus_events(engine, "alert")
        assert push.payload["kind"] == "critical_news" and push.payload["story_id"] == story.id
        assert push.payload["tickers"] == ["AAPL"]


@pytest.mark.parametrize("down", [False, True])
@pytest.mark.parametrize("tier", [Tier.INTERRUPT, Tier.DIGEST])
async def test_refusal_never_becomes_a_restorable_alert(
    tmp_path: Path, down: bool, tier: Tier
) -> None:
    fake = FakeMongo()
    clock = FakeClock(uk(*DAY, 10, 0))

    def candidate():
        if tier is Tier.INTERRUPT:
            return _critical(clock.now())
        return cand(at=clock.now(), tier=tier, story_id="s1", level=None, origin="news")

    async with _restart(tmp_path, fake, clock, "original") as (engine, store):
        first = await engine.submit(candidate(), clock.now())
        assert first.action == "new"
        if tier is Tier.DIGEST:
            assert [i.story_id for i in (await engine.build_digest("wake")).items] == ["s1"]
        assert await store.flush()
        original = await store.remote.alerts()
        assert len(original) == 1

    clock.advance(27 * 3600)
    # First refusal, then two restarts from the snapshot written by the preceding run.
    fake.server.down = down
    for _ in range(3):
        async with _restart(tmp_path, fake, clock, "later") as (engine, store):
            assert (await engine.submit(candidate(), clock.now())).action == "drop"
            assert (await engine.build_digest("restart")).items == []
            assert (
                await bus_events(engine, "digest", "alert", "alert_updated", "alert_deferred") == []
            )
            assert engine.gates.interrupts == []
            assert engine.gates.last_interrupt == {}
            assert engine.gates.alerts == engine.gates.story_alerts == {}
            assert store.localdb.fetch_sync("SELECT op FROM outbox WHERE collection='alerts'") == []
        clock.advance(60)
    fake.server.down = False
    async with _restart(tmp_path, fake, clock, "later") as (_, store):
        assert await store.flush()
        assert await store.remote.alerts() == original


@pytest.mark.parametrize("restart", [False, True])
async def test_failed_outbox_insert_keeps_attempt(tmp_path: Path, restart: bool) -> None:
    fake = FakeMongo()
    clock = FakeClock(uk(*DAY, 10, 0))

    async def retry(engine, store):
        result = await engine.submit(_critical(clock.now()), clock.now())
        assert result.action == "update"
        assert not await bus_events(engine, "alert", "alert_deferred")
        updates = await bus_events(engine, "alert_updated")
        assert [e.payload["id"] for e in updates] == ([] if restart else [result.alert.id])
        assert await store.flush()
        assert len(await store.remote.alerts()) == 1

    async with _restart(tmp_path, fake, clock, "same") as (engine, store):
        db = store.localdb
        db.execute_sync(
            "CREATE TEMP TRIGGER fail_alert BEFORE INSERT ON outbox WHEN NEW.op='add_alert' "
            "BEGIN SELECT RAISE(ABORT, 'outbox failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="outbox failed"):
            await engine.submit(_critical(clock.now()), clock.now())
        db.execute_sync("DROP TRIGGER fail_alert")
        assert await bus_events(engine, "alert") == []
        assert store.recovery.kv_get("alertkey:critical_news|s1|interrupt") is None
        [attempt] = await store.hot.alerts()
        assert attempt.seq is None and attempt.story_id == "s1"
        assert engine.gates.interrupts == [clock.now()]
        assert store.outbox_depth() == 0
        if not restart:
            await retry(engine, store)
    if restart:
        async with _restart(tmp_path, fake, clock, "same") as (engine, store):
            await retry(engine, store)


@pytest.mark.parametrize("pending", [False, True])
async def test_deferred_upgrade_survives_degraded_restart(tmp_path: Path, pending: bool) -> None:
    fake = FakeMongo()
    clock = FakeClock(uk(*DAY, 19, 0))

    def step(level):
        return cand(
            "MSFT",
            at=clock.now(),
            move=level + 0.2,
            level=level,
            kind=AlertKind.NEWS_AND_MOVE,
            story_id="s1",
        )

    async with _restart(tmp_path, fake, clock, "one") as (engine, store):
        first = await engine.submit(step(4), clock.now())
        assert first.action == "new" and first.alert.deferred
        assert await store.flush()
        fake.server.down = pending
        clock.advance(60)
        db = store.localdb
        db.execute_sync(
            "CREATE TEMP TRIGGER fail_upgrade BEFORE INSERT ON outbox WHEN NEW.op='update_alert' "
            "BEGIN SELECT RAISE(ABORT, 'upgrade failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="upgrade failed"):
            await engine.submit(step(7), clock.now())
        db.execute_sync("DROP TRIGGER fail_upgrade")
        assert (await store.hot.alerts())[0].ladder_level == 7
        assert engine.gates.alerts[first.alert.id].ladder_level == 7
        assert len(store.recovery.fetch_sync("SELECT k FROM kv WHERE k LIKE 'alertkey:%'")) == 1
        assert (await engine.submit(step(7), clock.now())).action == "drop"
        assert await bus_events(engine, "alert_updated", "alert") == []
        # The failed step is covered in memory. A subsequent successful save
        # still has to survive degraded recovery, including a legacy outbox.
        upgrade = engine.gates.alerts[first.alert.id]
        await store.update_alert(upgrade)
        assert upgrade.id == first.alert.id
        assert await store.flush() is not pending
        if pending:
            # Simulate an outbox left by a version that only persisted the original key.
            store.recovery.execute_sync(
                "DELETE FROM kv WHERE k = ?", ("alertkey:" + upgrade.dedupe_key,)
            )

    fake.server.down = True
    async with _restart(tmp_path, fake, clock, "two") as (engine, store):
        assert store.mode is StoreMode.DEGRADED
        assert (await engine.submit(step(7), clock.now())).action == "drop"
        assert await bus_events(engine, "alert_deferred", "alert") == []
        fake.server.down = False
        assert await store.flush()
        rows = await store.remote.alerts()
        assert [(a.id, a.ladder_level) for a in rows] == [(first.alert.id, 7)]
    fake.server.down = True
    async with _restart(tmp_path, fake, clock, "three") as (engine, store):
        assert (await engine.submit(step(7), clock.now())).action == "drop"
        assert await bus_events(engine, "alert_deferred", "alert") == []


def _future(clock: FakeClock, slug: str) -> NewsItem:
    return NewsItem(
        provider="massive_news",
        url=f"https://reuters.com/markets/{slug}",
        headline=f"Nvidia announces {slug}",
        published_at=clock.now() + timedelta(hours=5),
        first_seen_at=clock.now(),
        tickers=("NVDA",),
    )


@pytest.mark.parametrize("bad_url", ["https://reuters.com:bad/item", "https://[bad/item"])
@pytest.mark.parametrize("hours", [0, 5])
async def test_malformed_item_does_not_strand_news(bad_url: str, hours: int) -> None:
    clock = FakeClock(uk(*DAY, 10, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    good = _future(clock, "results").model_copy(
        update={"published_at": clock.now() - timedelta(minutes=1)}
    )
    malformed = _future(clock, "other").model_copy(
        update={"url": bad_url, "published_at": clock.now() + timedelta(hours=hours)}
    )
    for expected in (1, 0):
        articles = await engine.news_poller.ingest([good, malformed])
        assert len(articles) == expected
        await engine.on_news(articles)
    [story] = engine.clusterer.stories("NVDA")
    assert story.article_ids == [url_key_for(good.url)]
    await engine.stop()


async def test_reject_survives_memory_engine_restarts(tmp_path: Path) -> None:
    clock = FakeClock(uk(*DAY, 10, 0))
    item = _future(clock, "guidance")
    for delay in (0, 5, 1):
        clock.advance(delay * 3600)
        engine = make_engine(clock, FakeMarket(clock), state_dir=tmp_path)
        await engine.start(run_children=False)
        assert await engine.news_poller.ingest([item]) == []
        await engine.stop()


async def test_drained_reject_is_known_before_reconnect(tmp_path: Path) -> None:
    fake = FakeMongo()
    clock = FakeClock(uk(*DAY, 10, 0))
    item = _future(clock, "guidance")
    async with _restart(tmp_path, fake, clock, "one") as (engine, store):
        assert await engine.news_poller.ingest([item]) == []
        assert await store.flush()
    fake.server.down = True
    clock.advance(5 * 3600)
    async with _restart(tmp_path, fake, clock, "two") as (engine, store):
        assert store.mode is StoreMode.DEGRADED
        assert store.outbox_depth() == 0
        assert await engine.news_poller.ingest([item]) == []
        assert await store.hot.recent_articles("NVDA", item.first_seen_at) == []


@pytest.mark.parametrize("legacy", [False, True])
async def test_pending_reject_replay_preserves_both_histories(tmp_path: Path, legacy: bool) -> None:
    fake = FakeMongo()
    clock = FakeClock(uk(*DAY, 10, 0))
    online = _future(clock, "guidance")
    offline = _future(clock, "earnings")
    keys = {url_key_for(item.url) for item in (online, offline)}
    # A new state directory forces independent histories in Mongo and the offline outbox.
    async with _restart(tmp_path / "seed", fake, clock, "one") as (engine, store):
        assert await engine.news_poller.ingest([online]) == []
        assert await store.flush()
    fake.server.down = True
    async with _restart(tmp_path, fake, clock, "two") as (engine, store):
        assert await engine.news_poller.ingest([offline]) == []
        assert store.outbox_depth() == 1
        if legacy:  # an outbox from before local reject caching
            store.recovery.execute_sync("DELETE FROM kv WHERE k=?", (FUTURE_REJECTS_KEY,))
    fake.server.down = False
    clock.advance(5 * 3600)
    async with _restart(tmp_path, fake, clock, "three") as (engine, store):
        assert await store.flush()
        for target in (store.hot, store.remote):
            state = await target.get_ingest_state(FUTURE_REJECTS_KEY)
            assert state is not None and set(parse_rejects(state.cursor)) == keys
        assert await engine.news_poller.ingest([online, offline]) == []
    fake.server.down = True
    async with _restart(tmp_path, fake, clock, "four") as (engine, store):
        assert await engine.news_poller.ingest([online, offline]) == []


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "other, msft_count, nvda_count, pushes",
    [
        ("Nvidia rival AMD agrees to be acquired by Microsoft", 2, 2, 0),
        ("Microsoft to buy Nvidia competitor, AMD", 1, 1, 1),
        ("Microsoft to acquire a rival of Nvidia", 2, 1, 1),
        ("Rival of Nvidia agrees to be acquired by Microsoft", 2, 2, 0),
        ("Microsoft to acquire AMD, a rival of Nvidia", 2, 2, 0),
        ("AMD, backed by Nvidia, agrees to be acquired by Microsoft", 2, 2, 0),
        ("Microsoft to acquire Nvidia-backed CoreWeave", 2, 2, 0),
        ("Microsoft to buy AI startup backed by Nvidia", 2, 2, 0),
        ("Microsoft to buy AMD after Nvidia retreats", 2, 2, 0),
        ("Microsoft to buy Nvidia chip supplier", 1, 1, 1),
        ("Microsoft to buy NVDA's rival", 2, 2, 0),
        ("Microsoft to buy Jensen Huang", 2, 2, 0),
        ("Nvidia receives a $40 chip offer from Microsoft", 2, 1, 1),
        ("Microsoft to acquire AMD from Nvidia", 2, 2, 0),
        ("Microsoft to acquire AMD from rival Nvidia", 2, 2, 0),
        ("Microsoft to acquire AMD, beating rival Nvidia", 2, 2, 0),
        ("AMD to be acquired by Nvidia rival Microsoft", 1, 2, 0),
    ],
)
async def test_bystander_keeps_main_confirmation(other, msft_count, nvda_count, pushes, reverse):
    clock = FakeClock(et(*DAY, 10, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    await _poll_group(engine, clock, {"NVDA": 100, "MSFT": 100}, 2)
    pair = ["Microsoft to acquire Nvidia", other]
    if reverse:
        pair.reverse()
    for title, outlet in zip(pair, ("reuters", "bloomberg"), strict=True):
        await engine.on_news([make_article(title, ("MSFT", "NVDA"), clock.now(), outlet=outlet)])
        clock.advance(60)
    assert len(await bus_events(engine, "alert")) == pushes
    assert len(engine.clusterer.stories("MSFT")) == msft_count
    nvda = engine.clusterer.stories("NVDA")
    assert len(nvda) == nvda_count
    expected = Corroboration.CONFIRMED if pushes else Corroboration.SINGLE_SOURCE
    assert all(s.corroboration is expected for s in nvda)
    # An optional voice join cannot add confirmation to either ordinary story.
    await engine.on_news(
        [
            make_article(
                "NVDA agrees to be acquired by MSFT", ("MSFT", "NVDA"), clock.now(), outlet="wsj"
            )
        ]
    )
    confirmed = [
        s for s in engine.clusterer.stories("NVDA") if s.corroboration is Corroboration.CONFIRMED
    ]
    assert len(confirmed) == pushes
    assert all(s.event_type is EventType.TAKEOVER_TARGET for s in confirmed)
    events = await bus_events(engine, "alert")
    assert len(events) == pushes
    for push in events:
        assert push.payload["kind"] == "critical_news" and push.payload["tickers"] == ["NVDA"]
    await engine.stop()


@pytest.mark.parametrize("first_wake", [False, True])
@pytest.mark.parametrize("same_time", [False, True])
async def test_restart_before_shared_deal_digest(tmp_path, first_wake, same_time):
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    async with _restart(tmp_path, fake, clock, "initial") as (engine, _):
        await _poll_group(engine, clock, {"NVDA": 100}, 1)
        await engine.on_news([make_article("Microsoft to acquire Nvidia", "NVDA", clock.now())])
        first = clock.now()
        if first_wake:
            assert len((await engine.build_digest("wake")).items) == 1
        clock.advance(60)
        await engine.on_news(
            [
                make_article(
                    "Nvidia agrees to be acquired by Microsoft",
                    "NVDA",
                    first if same_time else clock.now(),
                    outlet="bloomberg",
                )
            ]
        )
        parts = engine.clusterer.stories("NVDA")
        active, passive = sorted(parts, key=lambda part: part.headline)
    async with _restart(tmp_path, fake, clock, "before-digest") as (engine, _):
        digest = await engine.build_digest("wake")
        assert len(digest.items) == int(not first_wake or same_time)
        assert len(await engine.store.alerts()) == 1 + int(same_time)
        if same_time:
            [item] = digest.items
            if first_wake:
                assert item.headline == passive.headline and "urls" not in item.model_dump()
            else:
                assert set(item.urls) == {s.sources[0].url for s in parts}
    async with _restart(tmp_path, fake, clock, "after-digest") as (engine, _):
        assert engine.gates.stories[active.id].digested_at == (first if first_wake else clock.now())
        # Main discounts a later publication as a follow-up. Only reports
        # published together both qualify for the digest in this schedule.
        if same_time:
            assert engine.gates.stories[passive.id].digested_at == clock.now()
        else:
            assert passive.id not in engine.gates.stories


def _deal_candidate(clock, story_id, tier=Tier.DIGEST):
    return cand(
        at=clock.now(),
        tier=tier,
        kind=AlertKind.NEWS_AND_MOVE,
        level=None,
        origin="news",
        story_id=story_id,
    )


@pytest.mark.parametrize("hour", [10, 18])
async def test_scheduled_wake_for_later_report(tmp_path, hour):
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    async with _restart(tmp_path, fake, clock, "initial") as (engine, store):
        await engine.gates.submit(_deal_candidate(clock, "a"), clock.now(), store)
        first = await engine.build_digest("wake")
        assert len(first.items) == 1
        clock.advance((hour - 10) * 3600 + 60)
        result = await engine.gates.submit(_deal_candidate(clock, "b"), clock.now(), store)
        assert result.action == "new" and result.alert.story_id == "b"
    async with _restart(tmp_path, fake, clock, "scheduler") as (engine, _):
        wake = await engine.digest_if_due(clock.now(), woke=True)
        if hour == 18:
            assert wake is not None and [i.story_id for i in wake.items] == ["b"]
            assert engine.gates.stories["b"].digested_at == clock.now()
        else:
            assert wake is None
        assert await engine.digest_if_due(clock.now(), woke=True) is None
        assert await engine.store.latest_digest() == (wake or first)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("delivered", [False, True])
async def test_split_preserves_undelivered_reports(tmp_path, restart, delivered):
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()

    async def check(engine, store):
        await engine.gates.submit(_deal_candidate(clock, "b"), clock.now(), store)
        digest = await engine.build_digest("wake")
        assert sorted(item.story_id for item in digest.items) == ([] if delivered else ["a", "b"])

    async with _restart(tmp_path, fake, clock, "initial") as (engine, store):
        await engine.gates.submit(_deal_candidate(clock, "a"), clock.now(), store)
        await engine.gates.submit(_deal_candidate(clock, "b"), clock.now(), store)
        if delivered:
            assert sorted(i.story_id for i in (await engine.build_digest("wake")).items) == [
                "a",
                "b",
            ]
        if not restart:
            await check(engine, store)
    if restart:
        async with _restart(tmp_path, fake, clock, "split") as (engine, store):
            await check(engine, store)


async def test_split_selects_ordinary_headline(monkeypatch):
    clock = FakeClock(et(*DAY, 10, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    active = "Microsoft to acquire Nvidia"
    passive = "Nvidia agrees to be acquired by Microsoft"
    for title in (active, passive):
        await engine.on_news([make_article(title, "NVDA", clock.now())])
    parts = engine.clusterer.stories("NVDA")
    first, peer = sorted(parts, key=lambda part: part.headline)
    await engine.build_digest("wake")
    candidate = _deal_candidate(clock, peer.id, Tier.DIGEST_PRIORITY)
    await engine.gates.submit(candidate, clock.now(), engine.store)
    # Scheduler counts require no story reads.
    get_story = engine.store.get_story

    async def joined_story(story_id):
        assert story_id not in {peer.id, first.id}
        return await get_story(story_id)

    with monkeypatch.context() as patch:
        patch.setattr(engine.store, "get_story", joined_story)
        await engine.digest_builder.pending_count(None, clock.now())
    await engine.store.upsert_story(first)
    await engine.store.upsert_story(peer)
    [item] = (await engine.build_digest("wake")).items
    assert (item.story_id, item.headline) == (peer.id, passive)
    await engine.stop()


@pytest.mark.parametrize("first_wake", [False, True])
async def test_mongo_clears_shared_digest(tmp_path, first_wake):
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    async with _restart(tmp_path, fake, clock, "initial") as (engine, store):
        await engine.gates.submit(_deal_candidate(clock, "a"), clock.now(), store)
        if first_wake:
            await engine.build_digest("wake")
        await engine.gates.submit(_deal_candidate(clock, "b"), clock.now(), store)
        await engine.gates.submit(
            _deal_candidate(clock, "b", tier=Tier.DIGEST_PRIORITY), clock.now(), store
        )
        await engine.build_digest("wake")
        assert all(
            "deal_digest" not in row.model_dump() for row in engine.gates.story_alerts.values()
        )
    async with _restart(tmp_path, fake, clock, "reloaded") as (_, store):
        rows = await store.alerts()
        assert sorted(r.story_id for r in rows) == ["a", "b", "b"]
        assert all("deal_digest" not in row.model_dump() for row in rows)


async def test_shared_deal_digest_restores_both_gate_histories(tmp_path):
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    cfg = engine_settings()
    async with _restart(tmp_path, fake, clock, "first", cfg) as (engine, _):
        await _poll_group(engine, clock, {"NVDA": 100}, 1)
        for title, outlet in [
            ("Microsoft to acquire Nvidia", "reuters"),
            ("Nvidia agrees to be acquired by Microsoft", "bloomberg"),
        ]:
            await engine.on_news([make_article(title, "NVDA", clock.now(), outlet=outlet)])
        digest = await engine.build_digest("wake")
        assert len(digest.items) == 1
        parts = engine.clusterer.stories("NVDA")
        assert len(parts) == 2
        assert all(engine.gates.stories[p.id].digested_at == clock.now() for p in parts)
    async with _restart(tmp_path, fake, clock, "without-snapshot", cfg) as (engine, _):
        assert all(engine.gates.stories[p.id].digested_at == clock.now() for p in parts)


@pytest.mark.parametrize("reverse", [False, True])
async def test_deal_evidence_survives_restart(tmp_path, reverse):
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    cfg = engine_settings()
    titles = ["Microsoft to acquire Nvidia", "Nvidia agrees to be acquired by Microsoft"]
    if reverse:
        titles.reverse()
    async with _restart(tmp_path, fake, clock, "state", cfg) as (engine, _):
        for title, outlet, price in zip(titles, ("reuters", "wsj"), (100, 101), strict=True):
            await _poll_group(engine, clock, {"NVDA": price}, 1)
            await engine.on_news([make_article(title, "NVDA", clock.now(), outlet=outlet)])
        stories = await engine.store.stories(et(*DAY, 9, 0))
        assert len(stories) == 2
        assert all(len(s.article_ids) == len(s.outlets) == 1 for s in stories)
        assert all(s.corroboration is Corroboration.SINGLE_SOURCE for s in stories)
        [story] = [s for s in stories if s.headline == titles[0]]
        assert not await bus_events(engine, "alert")
        [row] = await engine.store.alerts()
        assert row.story_id == story.id
    async with _restart(tmp_path, fake, clock, "state", cfg) as (engine, _):
        parts = engine.clusterer.stories("NVDA")
        assert [(part.headline, part.first_seen_price) for part in parts] == [
            (titles[0], 100),
            (titles[1], 101),
        ]
        await _poll_group(engine, clock, {"NVDA": 101}, 1)
        third = "Nvidia to be bought by Microsoft" if reverse else "Microsoft to buy Nvidia"
        await engine.on_news([make_article(third, "NVDA", clock.now(), outlet="bloomberg")])
        [push] = await bus_events(engine, "alert")
        assert push.payload["kind"] == "critical_news"
        assert {s["headline"] for s in push.payload["sources"]} == {titles[0], third}
        assert push.payload["story_id"] == story.id


@pytest.mark.parametrize("price", [" for $500 billion", ""])
async def test_deal_with_mixed_voice_anchors_keeps_both_major_reports(price) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    await _poll_group(engine, clock, {"NVDA": 100}, 2)
    seed = "Microsoft to acquire Nvidia"
    headline = "Nvidia agrees to be acquired by Microsoft"
    for title, outlet in [(seed, "local"), (headline, "reuters")]:
        await engine.on_news([make_article(title, "NVDA", clock.now(), outlet=outlet)])
        clock.advance(60)
    local, story = engine.clusterer.stories("NVDA")
    assert local.headline == seed
    assert story.headline == headline and story.corroboration is Corroboration.SINGLE_SOURCE
    assert not await bus_events(engine, "alert")
    third = "Nvidia to be bought by Microsoft" + price
    await engine.on_news([make_article(third, "NVDA", clock.now(), outlet="bloomberg")])
    stories = engine.clusterer.stories("NVDA")
    local, confirmed = stories
    assert local.headline == seed and len(local.article_ids) == 1
    assert len(confirmed.article_ids) == 2 and confirmed.headline == headline
    assert not await bus_events(engine, "alert")
    assert confirmed.corroboration is Corroboration.CONFIRMED
    await engine.stop()


@pytest.mark.parametrize("reverse", [False, True])
async def test_priced_bid_confirms_the_named_target(reverse: bool) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    await _poll_group(engine, clock, {"NVDA": 100}, 2)
    pair = ["Nvidia receives a $40 billion takeover offer from Microsoft", "MSFT to buy Nvidia"]
    if reverse:
        pair.reverse()
    for title, outlet in zip(pair, ("reuters", "bloomberg"), strict=True):
        await engine.on_news([make_article(title, "NVDA", clock.now(), outlet=outlet)])
        clock.advance(60)
    [push] = await bus_events(engine, "alert")
    assert push.payload["kind"] == "critical_news" and push.payload["tickers"] == ["NVDA"]
    await engine.stop()


@pytest.mark.parametrize("reverse", [False, True])
async def test_division_bids_keep_main_confirmation(reverse: bool) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    await _poll_group(engine, clock, {"NVDA": 100}, 2)
    pair = [
        "Nvidia receives a $4 billion buyout offer from Microsoft for its networking division",
        "Nvidia receives $4B takeover bid from MSFT for its networking unit",
    ]
    if reverse:
        pair.reverse()
    for title, outlet in zip(pair, ("reuters", "bloomberg"), strict=True):
        await engine.on_news([make_article(title, "NVDA", clock.now(), outlet=outlet)])
        clock.advance(60)
    [push] = await bus_events(engine, "alert")
    assert push.payload["kind"] == "critical_news"
    [story] = engine.clusterer.stories("NVDA")
    assert story.event_type is EventType.TAKEOVER_TARGET
    await engine.stop()


async def _poll_group(engine, clock, prices, minutes):
    for _ in range(minutes):
        now = clock.now()
        quotes = [
            quote(
                price,
                now,
                pc=100,
                pc_date=engine.book.expected_close(engine.calendar.session_day(now)).date(),
                ticker=symbol,
            )
            for symbol, price in prices.items()
        ]
        for q in quotes:
            engine.book.update(q)
        await engine.on_price_quotes(quotes, now)
        clock.advance(60)


@pytest.mark.parametrize("symbol", ["AAPL", "MSFT"])
async def test_group_still_in_wake_digest_after_company_news(symbol: str) -> None:
    clock = FakeClock(et(*DAY, 14, 0))
    cfg = engine_settings(price={"trigger_pct": 3.0})
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    prices = dict.fromkeys(["AAPL", "MSFT", "GOOGL"], 96.6)
    await _poll_group(engine, clock, prices, 4)
    [group] = await engine.store.alerts()
    assert group.kind is AlertKind.MARKET_WIDE and group.deferred
    await _poll_group(engine, clock, {**prices, symbol: 95.5}, 3)
    name = "Apple" if symbol == "AAPL" else "Microsoft"
    await engine.on_news([make_article(f"{name} plans new product line", symbol, clock.now())])
    await _poll_group(engine, clock, {**prices, symbol: 95.5}, 2)
    digest = await engine.build_digest("wake")
    [entry] = [item for item in digest.items if item.alert_id == group.id]
    assert entry.story_id is None and all(tk in entry.headline for tk in prices)
    assert engine.gates.alerts[group.id].story_id is None
    await engine.stop()


@pytest.mark.parametrize(
    "trigger,price,peer_price", [(3, 96.6, 96.6), (4, 104.5, 104.5), (4, 94.5, 96.8)]
)
@pytest.mark.parametrize("news_poll", [0, 1, 2])
@pytest.mark.parametrize("ticker", ["AAPL", "GOOGL"])
async def test_news_wins_its_own_step(trigger, price, peer_price, news_poll, ticker) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    cfg = engine_settings(price={"trigger_pct": trigger})
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    prices = dict.fromkeys(["AAPL", "MSFT", "GOOGL"], peer_price)
    prices[ticker] = price
    headline = (
        "Apple CEO Tim Cook resigns" if ticker == "AAPL" else "Alphabet plans new product line"
    )
    await _poll_group(engine, clock, prices, news_poll)
    await engine.on_news([make_article(headline, ticker, clock.now())])
    await _poll_group(engine, clock, prices, 4)
    pushes = await bus_events(engine, "alert")
    [own] = [p.payload for p in pushes if ticker in p.payload["tickers"]]
    assert own["kind"] == "news_and_move" and own["tickers"] == [ticker]
    assert own["story_id"] and headline in own["reason"]
    assert all(ticker not in p.payload["members"] for p in pushes)
    if peer_price == 96.8:
        assert len(pushes) == len(engine.gates.interrupts) == 1
    await _poll_group(engine, clock, {**prices, ticker: 92 if price < 100 else 108}, 4)
    higher = (await bus_events(engine, "alert"))[-1]
    assert higher.payload["ladder_level"] == 7 and higher.payload["tickers"] == [ticker]
    await engine.stop()


@pytest.mark.parametrize("order", list(permutations(("NVDA", "MSFT", "AAPL"))))
@pytest.mark.parametrize("trigger, peer", [(4, 95.5), (3, 96.5)])
async def test_pending_company_step_keeps_main_delivery(order, trigger, peer) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    cfg = engine_settings(price={"trigger_pct": trigger})
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[ticker] for ticker in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    assert tuple(engine.symbols) == order
    prices = {"NVDA": peer, "MSFT": peer, "AAPL": 100.0}
    await _poll_group(engine, clock, prices, 1)
    prices["AAPL"] = 94.5
    await _poll_group(engine, clock, prices, 1)
    headline = "Apple CEO Tim Cook resigns"
    await engine.on_news([make_article(headline, "AAPL", clock.now())])
    await _poll_group(engine, clock, prices, 4)
    pushes = await bus_events(engine, "alert")
    [group] = [p.payload for p in pushes if p.payload["kind"] == "market_wide"]
    digest = await engine.build_digest("wake")
    # On main a group-first cooldown sends the headline to the digest.
    # The 4% escalation at the 3% trigger still bypasses that cooldown.
    if order[0] == "AAPL" or trigger == 3:
        assert len(pushes) == 2
        [apple] = [p.payload for p in pushes if p.payload["kind"] == "news_and_move"]
        assert apple["tickers"] == ["AAPL"] and headline in apple["reason"]
        assert digest is None or not digest.items
        if order[0] == "AAPL":
            assert pushes[0].payload == apple and apple["ladder_level"] == 4
            assert set(group["members"]) == {"MSFT", "NVDA"}
        else:
            assert pushes[0].payload == group and set(group["members"]) == set(order)
            assert apple["ladder_level"] == 4 and apple["move_pct"] == -5.5
    else:
        assert len(pushes) == 1 and set(group["members"]) == set(order)
        [apple_item] = digest.items
        assert apple_item.headline == headline and apple_item.story_id
        assert apple_item.move_pct == -5.5
    await engine.stop()


@pytest.mark.parametrize("order", list(permutations(("NVDA", "MSFT", "AAPL"))))
@pytest.mark.parametrize("sign", [1, -1])
async def test_capped_news_keeps_reversal_group(order, sign) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    cfg = engine_settings()
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[ticker] for ticker in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    await _poll_group(engine, clock, dict.fromkeys(order, 100 + sign * 4.5), 4)
    await _poll_group(engine, clock, dict.fromkeys(order, 100.0), 5)
    prices = dict.fromkeys(order, 100 - sign * 4.5)
    await _poll_group(engine, clock, {**prices, "AAPL": 100.0}, 1)
    prices["AAPL"] = 100 - sign * 5.5
    await _poll_group(engine, clock, prices, 1)
    await engine.on_news([make_article("Apple CEO Tim Cook resigns", "AAPL", clock.now())])
    await _poll_group(engine, clock, prices, 6)
    first, reversal = await bus_events(engine, "alert")
    assert first.payload["direction"] != reversal.payload["direction"]
    for push in (first, reversal):
        assert push.payload["kind"] == "market_wide"
        assert sorted(push.payload["members"]) == sorted(order)
    rows = [
        a
        for a in await engine.store.alerts()
        if a.kind is AlertKind.MARKET_WIDE or a.ladder_level == 4
    ]
    assert len(rows) == 3 and sum(a.kind is AlertKind.MARKET_WIDE for a in rows) == 2
    [own] = [row for row in rows if row.ladder_level == 4]
    assert own.tickers == ["AAPL"] and own.tier is Tier.DIGEST_PRIORITY
    [headline] = (await engine.build_digest("wake")).items
    assert headline.alert_id == own.id and headline.move_pct == -sign * 5.5
    await engine.stop()


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("news_poll", [0, 1])
async def test_quiet_company_headline_survives_subtrigger_peers(sign, news_poll):
    clock = FakeClock(et(*DAY, 14, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    prices = {"NVDA": 100 + sign * 3.2, "MSFT": 100 + sign * 3.2, "AAPL": 100 + sign * 4.5}
    await _poll_group(engine, clock, dict.fromkeys(prices, 100), 1)
    await _poll_group(engine, clock, prices, news_poll)
    headline = "Apple plans new product line"
    await engine.on_news([make_article(headline, "AAPL", clock.now())])
    await _poll_group(engine, clock, prices, 5)
    digest = await engine.build_digest("wake")
    assert not await bus_events(engine, "alert")
    [apple] = [i for i in digest.items if headline in i.headline]
    assert apple.story_id
    await engine.stop()


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("with_news", [True, False])
async def test_deferred_step_not_repeated_in_later_group(sign, with_news):
    clock = FakeClock(et(*DAY, 14, 0))
    engine = make_engine(clock, FakeMarket(clock))
    await engine.start(run_children=False)
    prices = dict.fromkeys(["NVDA", "MSFT", "AAPL"], 100)
    await _poll_group(engine, clock, prices, 1)
    headline = "Apple plans new product line"
    if with_news:
        await engine.on_news([make_article(headline, "AAPL", clock.now())])
    price = 100 + sign * 4.5
    await _poll_group(engine, clock, {**prices, "AAPL": price}, 4)
    await _poll_group(engine, clock, dict.fromkeys(prices, price), 5)
    digest = await engine.build_digest("wake")
    assert not await bus_events(engine, "alert")
    rows = {a.id: a for a in await engine.store.alerts()}
    [apple] = [
        i
        for i in digest.items
        if rows[i.alert_id].tickers == ["AAPL"] and rows[i.alert_id].ladder_level == 4
    ]
    [group] = [i for i in digest.items if rows[i.alert_id].kind is AlertKind.MARKET_WIDE]
    assert "AAPL" not in group.headline and "AAPL" not in group.one_line
    assert set(rows[group.alert_id].members) == set(prices)
    assert apple.move_pct == sign * 4.5
    if with_news:
        assert headline in apple.headline
    assert all(any(ticker in rows[i.alert_id].tickers for i in digest.items) for ticker in prices)
    await engine.stop()


async def test_news_group_respects_opted_in_quiet_hours_exception() -> None:
    clock = FakeClock(et(*DAY, 14, 0))
    cfg = engine_settings(alerts={"quiet_hours_breakthrough": ["other"]})
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    prices = dict.fromkeys(["AAPL", "MSFT", "GOOGL"], 104.5)
    await _poll_group(engine, clock, prices, 2)
    await engine.on_news([make_article("Apple plans new product line", "AAPL", clock.now())])
    await _poll_group(engine, clock, prices, 3)
    [push] = await bus_events(engine, "alert")
    assert push.payload["kind"] == "news_and_move" and push.payload["story_id"]
    assert "Apple plans new product line" in push.payload["reason"]
    [group] = [a for a in await engine.store.alerts() if a.kind is AlertKind.MARKET_WIDE]
    assert group.deferred and set(group.members) == set(prices)
    [item] = (await engine.build_digest("wake")).items
    assert item.alert_id == group.id and all(ticker in item.headline for ticker in prices)
    await engine.stop()


def _fail_updates(db: LocalDB) -> None:
    db.execute_sync(
        "CREATE TEMP TRIGGER fail_update BEFORE INSERT ON outbox WHEN NEW.op='update_alert' "
        "BEGIN SELECT RAISE(ABORT, 'update failed'); END"
    )


@pytest.mark.parametrize("hour,event", [(10, "alert"), (15, "alert_deferred")])
async def test_composition_failure_prevents_publication(tmp_path: Path, hour, event) -> None:
    clock = FakeClock(et(*DAY, hour, 0))
    fake = FakeMongo()
    async with _restart(tmp_path, fake, clock, "push") as (engine, store):
        _fail_updates(store.localdb)
        with pytest.raises(sqlite3.IntegrityError, match="update failed"):
            await engine.submit(_critical(clock.now()), clock.now())
        store.localdb.execute_sync("DROP TRIGGER fail_update")
        assert await bus_events(engine, event, "alert_updated") == []
        await engine.submit(_critical(clock.now()), clock.now())
        [initial] = await bus_events(engine, "alert", "alert_deferred", "alert_updated")
        assert initial.type == "alert_updated" and initial.payload["kind"] == "critical_news"
        assert await store.flush()
        [remote] = await store.remote.alerts()
        assert remote.id == initial.payload["id"] and remote.seq == initial.seq
    async with _restart(tmp_path, fake, clock, "push") as (engine, _):
        await engine.submit(_critical(clock.now()), clock.now())
        assert await bus_events(engine, "alert", "alert_deferred", "alert_updated") == []


async def test_transient_update_failure_keeps_sequence_unset(tmp_path: Path) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    async with _restart(tmp_path, FakeMongo(), clock, "transient") as (engine, store):
        store.localdb.execute_sync(
            "CREATE TEMP TRIGGER fail_before_seq BEFORE INSERT ON outbox "
            "WHEN NEW.op='update_alert' AND json_extract(NEW.doc, '$.seq') IS NULL "
            "BEGIN SELECT RAISE(ABORT, 'update failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="update failed"):
            await engine.submit(_critical(clock.now()), clock.now())
        assert await bus_events(engine, "alert", "alert_deferred", "alert_updated") == []
        assert await store.flush()
        [remote] = await store.remote.alerts()
        assert remote.seq is None and remote.story_id == "s1"


@pytest.mark.parametrize("pending", [False, True])
async def test_offline_group_without_snapshot_or_event_log(tmp_path: Path, pending: bool) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    prices = dict.fromkeys(["MSFT", "GOOGL", "AAPL"], 95.5)
    async with _restart(tmp_path, fake, clock, "first") as (engine, store):
        await _poll_group(engine, clock, prices, 4)
        prices["NVDA"] = 95.4
        await _poll_group(engine, clock, prices, 4)
        [original] = await store.hot.alerts()
        assert set(original.members) == set(prices)
        if not pending:
            assert await store.flush()
        fake.server.down = True
    clock.advance(900)
    async with _restart(tmp_path, fake, clock, "fresh") as (engine, store):
        await _poll_group(engine, clock, prices, 5)
        assert await bus_events(engine, "alert", "alert_deferred", "alert_updated") == []
        assert engine.gates.alerts[original.id].members == original.members
        fake.server.down = False
        assert await store.flush()
        [remote] = await store.remote.alerts()
        assert remote.id == original.id and remote.members == original.members


@pytest.mark.parametrize("cache", ["cache_empty", "cache_loaded"])
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("original_arm", [0, 1])
@pytest.mark.parametrize("late_join", [False, True])
async def test_late_offline_group_preserves_new_price_cycle(
    tmp_path, sign, original_arm, late_join, cache
):
    clock = FakeClock(et(*DAY, 10))
    fake = FakeMongo()
    price = 100 + sign * 4.5
    async with _restart(tmp_path, fake, clock, "first") as (engine, store):
        if original_arm:
            await _poll_group(engine, clock, {"AAPL": price}, 4)
            await _poll_group(engine, clock, {"AAPL": 100}, 1)
            clock.advance(3600)
        prices = dict.fromkeys(("NVDA", "GOOGL", "MSFT"), price)
        if late_join:
            await _poll_group(engine, clock, prices, 4)
        prices["AAPL"] = price
        await _poll_group(engine, clock, prices, 4)
        [group] = [a for a in await store.hot.alerts() if a.kind is AlertKind.MARKET_WIDE]
        assert "AAPL" in group.members
        assert engine.gates.ladders["AAPL"].arm == original_arm
        assert await store.flush()
        fake.server.down = True
        # Only the reset survives in the primary outbox. The group is in the
        # recovery file, with no event log or snapshot in the next process.
        await _poll_group(engine, clock, {"AAPL": 100}, 1)
        assert engine.gates.ladders["AAPL"].arm == original_arm + 1
        # O-79: H1's recovery-file path alone, or with PR #25's local alert cache.
        if cache == "cache_empty":
            store.localdb.execute_sync("DELETE FROM recent_alerts")

    clock.advance(3600)
    async with _restart(tmp_path, fake, clock, "fresh") as (engine, store):
        ladder = engine.gates.ladders["AAPL"]
        assert ladder.arm == original_arm + 1
        if cache == "cache_empty":  # the late recovery copy brings the group
            assert group.id not in engine.gates.alerts
            assert [a.id for a in store.recovered_groups] == [group.id]
        else:  # the cache restored it at start; the recovery copy adds nothing
            assert group.id in engine.gates.alerts
            assert store.recovered_groups == []
        await _poll_group(engine, clock, {"AAPL": price}, 5)
        [event] = await bus_events(engine, "alert", "alert_deferred")
        assert event.type == "alert" and event.payload["tickers"] == ["AAPL"]
        assert event.payload["arm"] == original_arm + 1
        direction = "up" if sign > 0 else "down"
        assert ladder.alert_ids[4, direction, original_arm] == group.id
        assert ladder.alert_ids[4, direction, original_arm + 1] == event.payload["id"]


async def test_failed_story_attachment_keeps_story_in_gates(tmp_path: Path) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    async with _restart(tmp_path, FakeMongo(), clock, "attach") as (engine, store):
        await _poll_group(engine, clock, {"AAPL": 104.5}, 4)
        [initial] = await store.hot.alerts()
        _fail_updates(store.localdb)
        with pytest.raises(sqlite3.IntegrityError, match="update failed"):
            await engine.on_news(
                [make_article("Apple plans new product line", "AAPL", clock.now())]
            )
        store.localdb.execute_sync("DROP TRIGGER fail_update")
        story = engine.gates.alerts[initial.id].story_id
        assert story and (await store.hot.alerts())[0].story_id == story
        await _poll_group(engine, clock, {"AAPL": 104.5}, 2)
        assert await store.flush()
        [remote] = await store.remote.alerts()
        assert remote.story_id is None and remote.id == initial.id
        assert len(await bus_events(engine, "alert")) == 1
        assert await bus_events(engine, "alert_updated") == []


async def test_later_peers_do_not_regroup_a_company_step(tmp_path: Path) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    async with _restart(tmp_path, FakeMongo(), clock, "peers") as (engine, _):
        await engine.on_news([make_article("Apple plans new product line", "AAPL", clock.now())])
        prices = {"AAPL": 104.5}
        await _poll_group(engine, clock, prices, 3)
        prices.update(dict.fromkeys(["MSFT", "GOOGL", "NVDA"], 104.6))
        await _poll_group(engine, clock, prices, 4)
        first, group = await bus_events(engine, "alert")
        assert first.payload["tickers"] == ["AAPL"]
        assert set(group.payload["members"]) == {"MSFT", "GOOGL", "NVDA"}
        await engine.submit(_critical(clock.now()), clock.now())
        assert (await bus_events(engine, "alert"))[-1].payload["kind"] == "critical_news"


@pytest.mark.parametrize("sign", [-1, 1])
async def test_group_join_is_covered_after_failed_update(tmp_path: Path, sign: int) -> None:
    clock = FakeClock(et(*DAY, 10, 0))
    async with _restart(tmp_path, FakeMongo(), clock, "group") as (engine, store):
        prices = dict.fromkeys(["AAPL", "MSFT", "GOOGL"], 100 + sign * 4.5)
        await _poll_group(engine, clock, prices, 4)
        [initial] = await store.hot.alerts()
        assert set(initial.members) == set(prices)
        prices["NVDA"] = 100 + sign * 4.6
        _fail_updates(store.localdb)
        with pytest.raises(sqlite3.IntegrityError, match="update failed"):
            await _poll_group(engine, clock, prices, 4)
        store.localdb.execute_sync("DROP TRIGGER fail_update")
        assert engine.gates.alerts[initial.id].members == [*initial.members, "NVDA"]
        assert engine.gates.groups[initial.direction.value].members == [*initial.members, "NVDA"]
        await _poll_group(engine, clock, prices, 5)
        assert await store.flush()
        [remote] = await store.remote.alerts()
        assert remote.id == initial.id and remote.members == initial.members
        assert set(engine.gates.alerts[initial.id].members) == set(prices)
        assert len(await bus_events(engine, "alert")) == 1
        assert await bus_events(engine, "alert_updated") == []


@pytest.mark.parametrize("month,day", [(3, 18), (10, 28), (12, 16)])
async def test_overnight_upgrade_uses_current_session(tmp_path: Path, month, day) -> None:
    clock = FakeClock(et(2026, month, day - 1, 16, 5))
    fake = FakeMongo()
    async with _restart(tmp_path, fake, clock, "overnight") as (engine, store):
        await _poll_group(engine, clock, {"MSFT": 100}, 2)
        await engine.on_news(
            [make_article("Microsoft plans new product line", "MSFT", clock.now())]
        )
        await _poll_group(engine, clock, {"MSFT": 108}, 6)
        await _poll_group(engine, clock, {"MSFT": 100}, 6)
        await engine.on_news(
            [make_article("Microsoft Q3 earnings beat forecasts", "MSFT", clock.now())]
        )
        await _poll_group(engine, clock, {"MSFT": 105}, 6)
        rows = [r for r in await store.hot.alerts() if r.ladder_level]
        assert sorted((r.arm, r.ladder_level) for r in rows) == [(0, 7), (1, 4)]
        original = next(r for r in rows if r.arm == 1)
        clock.advance((et(2026, month, day, 4, 1) - clock.now()).total_seconds())
        await _poll_group(engine, clock, {"MSFT": 108}, 7)
        assert await store.flush()
        if month != 12:
            updated = engine.gates.alerts[original.id]
            assert updated.session_day == engine.calendar.session_day(clock.now())
            assert (updated.price, updated.arm, updated.ladder_level) == (108, 0, 7)
            for row in [*rows, updated]:
                assert store.recovery.kv_get("alertkey:" + row.dedupe_key)
            assert (await store.remote.alerts_on(updated.session_day))[0].id == original.id
    async with _restart(tmp_path, fake, clock, "overnight") as (engine, store):
        await _poll_group(engine, clock, {"MSFT": 108}, 4)
        assert not await bus_events(engine, "alert", "alert_deferred")


@pytest.mark.parametrize("month,day", [(3, 18), (10, 28)])
async def test_overnight_upgrade_same_rung_survives_memory_restart(tmp_path, month, day) -> None:
    clock = FakeClock(et(2026, month, day - 1, 16, 5))
    log = MemoryEventLog()
    engine = make_engine(clock, FakeMarket(clock), state_dir=tmp_path, event_log=log)
    await engine.start(run_children=False)
    await _poll_group(engine, clock, {"MSFT": 100}, 2)
    await engine.on_news(
        [make_article("Microsoft Q3 earnings beat forecasts", "MSFT", clock.now())]
    )
    await _poll_group(engine, clock, {"MSFT": 104.5}, 6)
    [first] = await bus_events(engine, "alert_deferred")
    clock.advance((et(2026, month, day, 4, 1) - clock.now()).total_seconds())
    await _poll_group(engine, clock, {"MSFT": 105.5}, 7)
    row = engine.gates.alerts[first.payload["id"]]
    assert row.session_day == engine.calendar.session_day(clock.now())
    assert row.price == 105.5 and row.ladder_level == 4
    await engine.stop()

    engine = make_engine(clock, FakeMarket(clock), state_dir=tmp_path, event_log=log)
    await engine.start(run_children=False)
    [saved] = await engine.store.alerts_on(row.session_day)
    assert saved.id == row.id and saved.price == row.price
    assert (4, "up", 0) in engine.gates.ladders["MSFT"].fired
    await _poll_group(engine, clock, {"MSFT": 105.5}, 4)
    assert len(await bus_events(engine, "alert_deferred", "alert")) == 1
    await engine.stop()


@pytest.mark.parametrize("move, level", [(5.5, 4), (7.5, 7)])
async def test_deferred_reversal_displays_new_sign_and_recovers_original_step(move, level):
    clock = FakeClock(uk(*DAY, 19, 0))
    log = MemoryEventLog()
    engine = make_engine(clock, FakeMarket(clock), event_log=log)
    await engine.start(run_children=False)
    for amount, step in [(-4.5, 4), (move, level)]:
        candidate = cand(
            "MSFT",
            at=clock.now(),
            move=amount,
            level=step,
            kind=AlertKind.NEWS_AND_MOVE,
            story_id="reversal",
        )
        await engine.submit(candidate, clock.now())
        clock.advance(60)
    [stored] = await engine.store.alerts()
    assert stored.direction.value == "down" and stored.ladder_level == level
    shown = await Views(engine).last_alert("MSFT", clock.now())
    assert shown.move_pct == move and shown.direction.value == "up"
    if level == 7:
        [update] = await bus_events(engine, "alert_updated")
        assert update.payload["direction"] == "up" and update.payload["move_pct"] == move
    await engine.stop()

    restarted = make_engine(clock, FakeMarket(clock), event_log=log)
    await restarted.start(run_children=False)
    assert (level, "down", 0) in restarted.gates.ladders["MSFT"].fired
    assert (level, "up", 0) not in restarted.gates.ladders["MSFT"].fired
    await restarted.stop()


async def test_deferred_upgrade_refused_key_is_not_committed(tmp_path: Path) -> None:
    clock = FakeClock(uk(*DAY, 19, 0))
    async with _restart(tmp_path, FakeMongo(), clock, "collision") as (engine, store):
        low = cand(
            "MSFT", at=clock.now(), move=4.5, level=4, kind=AlertKind.NEWS_AND_MOVE, story_id="s1"
        )
        first = await engine.submit(low, clock.now())
        high = low.with_(move_day=8, ladder_level=7)
        held = first.alert.model_copy(update={"ladder_level": 7})
        store.hot.retire_alert_key(held.dedupe_key, "different-owner")
        for _ in range(3):
            assert (await engine.submit(high, clock.now())).action == "drop"
        assert engine.gates.alerts[first.alert.id].ladder_level == 4
        assert (await store.hot.alerts())[0].ladder_level == 4
        assert not await bus_events(engine, "alert_updated")


@pytest.mark.parametrize("move", [8.0, -8.0, 5.5])
async def test_deferred_observation_across_bell(tmp_path: Path, move: float) -> None:
    clock = FakeClock(et(*DAY, 15, 55))
    fake = FakeMongo()
    after = round(105 * (1 + move / 100), 3)
    async with _restart(tmp_path, fake, clock, "bell") as (engine, store):
        await engine.on_news(
            [make_article("Microsoft plans new product line", "MSFT", clock.now())]
        )
        await _poll_group(engine, clock, {"MSFT": 104.5}, 5)
        [first] = await store.hot.alerts()
        assert first.ladder_level == 4 and first.ref_price == 100 and first.deferred
        await _poll_group(engine, clock, {"MSFT": 105}, 1)
        await _poll_group(engine, clock, {"MSFT": after}, 8)
        assert await store.flush()
        [hot] = await store.hot.alerts()
        [remote] = await store.remote.alerts()
        for row in (engine.gates.alerts[first.id], hot, remote):
            assert row.id == first.id
            assert row.ladder_level == (7 if abs(move) >= 7 else 4)
            assert row.price == after and row.move_pct == pytest.approx(move)
            assert row.ref_price == 105 and row.ref_time == et(*DAY, 16, 0)
            assert row.reference_type is ReferenceType.SESSION_CLOSE
            assert row.session is Session.POST and row.extended
            assert row.prev_close_price == 100 and row.move_prev_close_pct == pytest.approx(
                after - 100
            )
            assert row.direction.value == ("up" if move > 0 else "down")
    async with _restart(tmp_path, fake, clock, "bell") as (engine, store):
        await _poll_group(engine, clock, {"MSFT": after}, 8)
        assert await bus_events(engine, "alert_deferred", "alert") == []
        [saved] = await store.hot.alerts()
        assert saved.ref_price == 105 and saved.id == first.id


@pytest.mark.parametrize("down", [False, True])
@pytest.mark.parametrize("restart_after_switch", [False, True])
async def test_group_member_rearms_on_first_poll_after_bell_restart(
    tmp_path: Path, down: bool, restart_after_switch: bool
) -> None:
    fake = FakeMongo()
    clock = FakeClock(et(*DAY, 15, 55))
    prices = dict.fromkeys(("NVDA", "AAPL", "MSFT"), 104.50)
    async with _restart(tmp_path, fake, clock, "bell") as (engine, store):
        await _poll_group(engine, clock, prices, 6)
        [group] = await store.hot.alerts()
        assert group.kind is AlertKind.MARKET_WIDE
        assert group.reference_type is ReferenceType.PREV_REGULAR_CLOSE
        assert set(group.members) == set(prices)
    fake.server.down = down
    if restart_after_switch:
        async with _restart(tmp_path, fake, clock, "bell") as (engine, store):
            await _poll_group(engine, clock, prices, 1)
            assert engine.gates.ladders["AAPL"].arm == 1
    prices["AAPL"] = 109.50
    async with _restart(tmp_path, fake, clock, "bell") as (engine, store):
        await _poll_group(engine, clock, prices, 8)
        [event] = await bus_events(engine, "alert_deferred")
        assert event.payload["tickers"] == ["AAPL"]
        assert event.payload["reference_type"] == ReferenceType.SESSION_CLOSE.value
        assert event.payload["ref_price"] == 104.50
        assert event.payload["ladder_level"] == 4
        assert event.payload["arm"] == 1


@pytest.mark.parametrize("sign", [1, -1])
async def test_same_direction_crossings_restart_at_new_close(tmp_path: Path, sign: int) -> None:
    fake = FakeMongo()
    clock = FakeClock(et(*DAY, 15, 40))
    close = 100 + sign * 4.5
    prices = dict.fromkeys(("NVDA", "AAPL", "MSFT"), close)
    async with _restart(tmp_path, fake, clock, "session") as (engine, store):
        await _poll_group(engine, clock, prices, 21)
        prices = dict.fromkeys(prices, close * (1 + sign * 0.045))
        await _poll_group(engine, clock, prices, 8)
        rows = await store.hot.alerts()
        assert [(a.kind, a.reference_type) for a in rows] == [
            (AlertKind.MARKET_WIDE, ReferenceType.PREV_REGULAR_CLOSE),
            (AlertKind.MARKET_WIDE, ReferenceType.SESSION_CLOSE),
        ]
        assert all(set(a.members) == set(prices) for a in rows)
        assert len(await bus_events(engine, "alert_deferred")) == 2
    clock.advance(15 * 60)
    async with _restart(tmp_path, fake, clock, "session") as (engine, store):
        await _poll_group(engine, clock, prices, 8)
        assert await bus_events(engine, "alert_deferred", "alert") == []
