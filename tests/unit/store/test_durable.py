"""DurableStore: hot window + SQLite outbox in front of Mongo (BUILD_PLAN P9b) [O-25, O-67]."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pymongo.errors import ConnectionFailure

from newsengine.api.app import create_app
from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.cluster.embedder import HashingEmbedder
from newsengine.config import Settings
from newsengine.engine.pipeline import Engine
from newsengine.localdb import LocalDB
from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    BarRes,
    Digest,
    DigestReason,
    IngestState,
    LatestPrice,
    PriceBar,
    PriceTick,
    ReferenceType,
    Session,
    SourceRef,
    Story,
    Tier,
)
from newsengine.recording.replay import ReplayTransport, load_lines
from newsengine.store.durable import DurableStore, StoreMode
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from newsengine.summarise import FakeSummariser
from newsengine.taxonomy import EventType
from tests.fakes import fixture_day
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import et

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def remote_on(fake: FakeMongo) -> MongoStore:
    return MongoStore("mongodb://fake", "newsengine", client_factory=fake)


def durable(
    fake: FakeMongo, db: LocalDB, clock: FakeClock, **kw: Any
) -> tuple[DurableStore, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    store = DurableStore(
        remote_on(fake),
        InMemoryStore(),
        db,
        clock,
        tickers=["NVDA", "AAPL"],
        on_status=lambda k, p: events.append((k, p)),
        **kw,
    )
    return store, events


def art(n: int, **kw: Any) -> Article:
    base: dict[str, Any] = dict(
        canonical_url=f"https://reuters.com/a{n}",
        outlet_id="reuters",
        title=f"Headline {n}",
        title_norm=f"headline {n}",
        one_line=f"One line {n}",
        published_at=NOW - timedelta(hours=1),
        seen_at=NOW - timedelta(hours=1),
        tickers=["NVDA"],
        embedding=[1.0, 0.0, float(n)],
    )
    base.update(kw)
    return Article(**base)


def alert(n: int, **kw: Any) -> Alert:
    base: dict[str, Any] = dict(
        id=f"al{n}",
        seq=n,
        tier=Tier.INTERRUPT,
        kind=AlertKind.NEWS_AND_MOVE,
        tickers=["NVDA"],
        story_id=f"s{n}",
        session_day=date(2026, 12, 17),
        ref_price=136.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        session=Session.REGULAR,
        reason=f"reason {n}",
        url="https://reuters.com/x",
        created_at=NOW + timedelta(minutes=n),
        updated_at=NOW + timedelta(minutes=n),
    )
    base.update(kw)
    return Alert(**base)


def story(n: int) -> Story:
    return Story(
        id=f"s{n}",
        ticker="NVDA",
        event_type=EventType.EARNINGS,
        first_seen=NOW - timedelta(hours=2),
        last_seen=NOW - timedelta(hours=1),
        seed_article_id="a",
        headline_article_id="a",
        headline=f"Story {n}",
        one_line="one line",
        sources=[SourceRef(url="https://reuters.com/s", headline="Story")],
    )


async def write_everything(store: DurableStore) -> None:
    """One of every write the engine makes."""
    tick = PriceTick(ts=NOW, symbol="NVDA", source="f", price=100, session=Session.REGULAR)
    await store.add_ticks([tick])
    await store.upsert_bars([PriceBar(symbol="NVDA", res=BarRes.M1, t=NOW, o=1, h=2, l=1, c=2)])
    await store.set_latest(
        LatestPrice(symbol="NVDA", price=100, as_of=NOW, source="f", session=Session.REGULAR)
    )
    await store.upsert_article(art(1))
    await store.upsert_article(art(1, snippet="second version"))
    await store.upsert_story(story(1))
    await store.add_alert(alert(1))
    a = alert(1)
    a.delivered = {"digest": NOW}
    await store.update_alert(a)
    await store.add_digest(
        Digest(
            id="d1",
            created_at=NOW,
            window_from=NOW,
            window_to=NOW,
            reason=DigestReason.WORK_START,
        )
    )
    await store.set_ingest_state(IngestState(key="news:finnhub", watermark=NOW))
    await store.compact("articles", 0, 1, NOW - timedelta(days=14), ["snippet"])
    await store.expire(NOW)
    await store.add_retention_run({"started_at": NOW, "bars": {"1m": 1}})


async def remote_state(fake: FakeMongo) -> dict[str, Any]:
    """Everything a fresh MongoStore reads back (the remote state, through the Store API)."""
    r = remote_on(fake)
    old = NOW - timedelta(days=30)
    state = {
        "ticks": await r.ticks("NVDA", old, NOW),
        "bars": await r.bars("NVDA", "1m", old, NOW),
        "latest": await r.all_latest(),
        "articles": await r.recent_articles("NVDA", old),
        "stories": await r.stories(old),
        "alerts": await r.alerts(),
        "digest": await r.latest_digest(),
        "ingest": await r.get_ingest_state("news:finnhub"),
        "runs": len(fake.db()["retention_runs"].docs),
    }
    await r.close()
    return state


# ------------------------------------------------------------------ outbox basics


async def test_writes_never_touch_mongo_and_drain_in_order(tmp_path: Path) -> None:
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock)
    await store.init()
    fake.server.calls.clear()
    await write_everything(store)
    assert fake.server.calls == []  # writes only hit the hot store and SQLite
    assert store.outbox_depth() == 13
    ops = [r[0] for r in db.fetch_sync("SELECT op FROM outbox ORDER BY id")]
    assert ops[:3] == ["add_ticks", "upsert_bars", "set_latest"]
    assert await store.drain() == 13
    assert store.outbox_depth() == 0 and store.dead == 0
    st = await remote_state(fake)
    assert [a.snippet for a in st["articles"]] == ["second version"]
    [got] = st["alerts"]
    assert got.delivered == {"digest": NOW}
    assert st["runs"] == 1
    db.close()


async def test_drain_is_ordered_and_idempotent(tmp_path: Path) -> None:
    """Replaying the whole outbox twice (a crash between 'written' and 'deleted') leaves the
    same remote state."""
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock)
    await store.init()
    await write_everything(store)
    rows = db.fetch_sync("SELECT collection, op, doc, created FROM outbox ORDER BY id")
    await store.drain()
    once = await remote_state(fake)
    for row in rows:  # put every row back, as if none had been deleted
        db.execute_sync(
            "INSERT INTO outbox (collection, op, doc, created) VALUES (?, ?, ?, ?)", row
        )
    assert await store.drain() == len(rows)
    twice = await remote_state(fake)
    once.pop("runs"), twice.pop("runs")  # the run log is append-only by design
    assert twice == once
    db.close()


async def test_outbox_survives_restart(tmp_path: Path) -> None:
    """Rows written while Mongo was down are still there after a restart, are visible in the
    new hot store at once, and drain when Mongo is back."""
    fake = FakeMongo()
    fake.down = True
    path = tmp_path / "l.sqlite3"
    clock = FakeClock(NOW)
    db = LocalDB(path)
    store, events = durable(fake, db, clock)
    await store.init()  # Mongo down at start: degraded, not a crash
    assert store.mode is StoreMode.DEGRADED and [k for k, _ in events] == ["store_degraded"]
    await store.add_alert(alert(1))
    await store.upsert_article(art(1))
    assert await store.drain() == 0
    db.close()  # the process dies; no close(), no final drain

    db2 = LocalDB(path)
    store2, events2 = durable(fake, db2, clock)
    await store2.init()  # still down
    assert store2.outbox_depth() == 2
    assert [a.id for a in await store2.alerts()] == ["al1"]  # replayed into the hot store
    assert await store2.add_alert(alert(1, id="dup")) is False  # and deduped there
    fake.down = False
    assert await store2.drain() == 2
    assert [k for k, _ in events2] == ["store_degraded", "store_recovered"]
    st = await remote_state(fake)
    assert [a.id for a in st["alerts"]] == ["al1"]
    assert len(st["articles"]) == 1
    db2.close()


async def test_poison_row_is_dead_lettered_not_blocking(tmp_path: Path) -> None:
    fake = FakeMongo()
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, FakeClock(NOW))
    await store.init()
    db.execute_sync(
        "INSERT INTO outbox (collection, op, doc, created) VALUES ('x', 'no_such_op', '{}', '')"
    )
    await store.add_alert(alert(1))
    assert await store.drain() == 1
    assert store.dead == 1 and store.status()["dead_letters"] == 1
    assert store.mode is StoreMode.MONGO
    [(op, err)] = db.fetch_sync("SELECT op, error FROM outbox_dead")
    assert op == "no_such_op" and "unknown outbox op" in err
    db.close()


async def test_reads_past_the_window_merge_mongo_and_hot(tmp_path: Path) -> None:
    """Old history comes from Mongo, recent rows from the hot store; while degraded the hot
    store answers alone (never an error, never a blank)."""
    fake = FakeMongo()
    old_alert = alert(1, created_at=NOW - timedelta(days=10), updated_at=NOW - timedelta(days=10))
    seed = remote_on(fake)
    await seed.init()
    await seed.add_alert(old_alert)
    await seed.upsert_story(story(7))
    db = LocalDB(tmp_path / "l.sqlite3")
    store, events = durable(fake, db, FakeClock(NOW))
    await store.init()
    await store.add_alert(alert(2))
    assert [a.id for a in await store.alerts()] == ["al1", "al2"]  # merged
    assert [a.id for a in await store.alerts(since=NOW)] == ["al2"]  # hot window only
    assert (await store.get_story("s7")) is not None  # warmed into hot
    fake.down = True
    assert [a.id for a in await store.alerts()] == ["al2"]  # degraded: hot only
    assert store.mode is StoreMode.DEGRADED
    assert [k for k, _ in events] == ["store_degraded"]
    db.close()


async def test_update_alert_older_than_window_uses_mongo_copy(tmp_path: Path) -> None:
    """A digest after days away marks a row only Mongo holds: its marks are merged (O-67)."""
    fake = FakeMongo()
    seed = remote_on(fake)
    await seed.init()
    old = alert(1, created_at=NOW - timedelta(days=5), updated_at=NOW - timedelta(days=5))
    old.delivered = {"push": NOW - timedelta(days=5)}
    await seed.add_alert(old)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, FakeClock(NOW))
    await store.init()
    stale = old.model_copy(deep=True)
    stale.delivered = {"digest": NOW}
    await store.update_alert(stale)
    [hot] = await store.hot.alerts()
    assert set(hot.delivered) == {"push", "digest"}
    await store.drain()
    [remote] = await remote_on(fake).alerts()
    assert set(remote.delivered) == {"push", "digest"}
    with pytest.raises(KeyError):
        await store.update_alert(alert(9))
    db.close()


async def test_drainer_backs_off_and_recovers(tmp_path: Path) -> None:
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, events = durable(fake, db, clock, idle_s=30)
    await store.init()
    task = asyncio.create_task(store.run())
    await clock.settle()
    fake.down = True
    await store.add_alert(alert(1))
    await clock.run_until(NOW + timedelta(minutes=10))
    assert store.mode is StoreMode.DEGRADED and store.outbox_depth() == 1
    attempts = len([c for c in fake.server.calls if c[0] == "insert_one"])
    fake.down = False
    await clock.run_until(NOW + timedelta(minutes=12))
    assert store.mode is StoreMode.MONGO and store.outbox_depth() == 0
    assert [k for k, _ in events] == ["store_degraded", "store_recovered"]
    # backoff: 1, 2, 4 .. 60 s over 10 minutes is about 14 tries, not 600
    assert attempts < 20
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    db.close()


async def test_idle_probe_notices_an_outage(tmp_path: Path) -> None:
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, events = durable(fake, db, clock, idle_s=30)
    await store.init()
    task = asyncio.create_task(store.run())
    fake.down = True
    await clock.run_until(NOW + timedelta(minutes=2))
    assert store.mode is StoreMode.DEGRADED
    assert store.status()["ok"] is False and await store.ping() is False
    fake.down = False
    await clock.run_until(NOW + timedelta(minutes=5))
    assert store.mode is StoreMode.MONGO
    assert [k for k, _ in events] == ["store_degraded", "store_recovered"]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    db.close()


async def test_hot_window_evicts_only_drained_rows(tmp_path: Path) -> None:
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock, hot_window_h=24)
    await store.init()
    await store.add_alert(alert(1))
    clock.advance(4 * 86400)
    await store._maybe_evict()
    assert len(await store.hot.alerts()) == 1  # not drained yet: kept
    await store.drain()
    await store._maybe_evict()
    assert await store.hot.alerts() == []  # Mongo has it now
    assert [a.id for a in await store.alerts()] == ["al1"]  # still readable, from Mongo
    db.close()


# ------------------------------------------------------------------ the 1-hour outage [O-25]

OUTAGE_FROM = et(2026, 12, 16, 9, 40)
OUTAGE_TO = et(2026, 12, 16, 10, 40)
ALERT_PATH_TASKS = {"supervised:prices", "supervised:news", "supervised:catch_up"}


@pytest.mark.slow
async def test_one_hour_mongo_outage(tmp_path: Path) -> None:
    """Mongo raises ConnectionFailure for 60 minutes of the fixture day (09:40 to 10:40 ET,
    across the NVDA news + early move). Nothing is lost, the alert path never calls Mongo,
    the API answers throughout, and the mode flips mongo -> mongo_degraded -> mongo with
    exactly two status events."""
    fake = FakeMongo()
    callers: set[str] = set()
    clock = FakeClock(fixture_day.START)
    transport = ReplayTransport(load_lines(fixture_day.FIXTURE_DIR), clock)
    db = LocalDB(tmp_path / "local.sqlite3")
    log_ = MemoryEventLog()
    store = DurableStore(
        remote_on(fake), InMemoryStore(), db, clock, tickers=["NVDA", "AAPL", "MSFT"]
    )
    real_call = store._call

    async def watched_call(aw: Any) -> Any:
        """Every Mongo call goes through here, in the task that asked for it."""
        task = asyncio.current_task()
        name = task.get_name() if task is not None else "?"
        if name.startswith("supervised:"):
            callers.add(name)
        if name in ALERT_PATH_TASKS:
            aw.close()
            raise AssertionError(f"{name} awaited Mongo")
        return await real_call(aw)

    store._call = watched_call  # type: ignore[method-assign]
    eng = Engine.build(
        fixture_day.settings(),
        clock,
        store,
        transport=transport,
        summariser=FakeSummariser(clock=clock),
        embedder=HashingEmbedder(),
        event_log=log_,
        localdb=db,
    )
    await eng.start()
    api = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(eng.settings, engine=eng)),
        base_url="http://localhost",
    )
    await clock.run_until(OUTAGE_FROM)
    fake.down = True
    seen_degraded = False
    for minute in range(5, 61, 5):  # the API answers all through the outage
        await clock.run_until(OUTAGE_FROM + timedelta(minutes=minute))
        seen_degraded |= store.mode is StoreMode.DEGRADED
        state = await api.get("/state")
        alerts = await api.get("/alerts", params={"limit": 500})
        health = await api.get("/health")
        assert state.status_code == alerts.status_code == health.status_code == 200
        assert {t["symbol"] for t in state.json()} >= {"NVDA", "AAPL"}
    assert seen_degraded
    during = (await api.get("/alerts", params={"limit": 500})).json()["items"]
    assert any(a["tickers"] == ["NVDA"] for a in during)  # the NVDA alert, served from hot
    assert store.outbox_depth() > 0
    assert (await api.get("/health")).json()["store"]["mode"] == "mongo_degraded"
    fake.down = False
    await clock.run_until(fixture_day.END)
    assert store.mode is StoreMode.MONGO
    assert store.outbox_depth() == 0 and store.dead == 0
    hot_alerts = await store.hot.alerts(limit=10_000)
    status = [e for e in await log_.since(0) or [] if e.type == "status"]
    kinds = [e.payload["kind"] for e in status if e.payload["kind"].startswith("store_")]
    assert kinds == ["store_degraded", "store_recovered"]
    await api.aclose()
    await eng.stop()

    # zero lost alerts: Mongo holds every alert the engine made, exactly the in-memory run's
    remote = await remote_on(fake).alerts(limit=10_000)
    assert sorted(a.id for a in remote) == sorted(a.id for a in hot_alerts)
    baseline = await fixture_day.cached_day()
    assert sorted(a.dedupe_key for a in remote) == sorted(a.dedupe_key for a in baseline.alerts)
    published = {e.payload["id"] for e in await log_.since(0) or [] if e.type == "alert"}
    assert published <= {a.id for a in remote}
    # the alert path never called Mongo at all; only the drainer and retention did
    assert callers <= {"supervised:outbox", "supervised:retention"}
    assert "supervised:outbox" in callers


async def test_alert_write_with_mongo_hanging_does_not_wait(tmp_path: Path) -> None:
    """Even a Mongo that hangs (no error, no answer) never delays a write."""
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock, remote_timeout_s=5)
    await store.init()
    await store.wait_for_recovery()
    hang = asyncio.Event()

    async def never(*a: Any, **k: Any) -> None:
        await hang.wait()

    fake.db()["alerts"].insert_one = never  # type: ignore[method-assign]
    assert await store.add_alert(alert(1)) is True  # returns at once
    drain = asyncio.create_task(store.drain())
    await clock.run_until(NOW + timedelta(seconds=6))
    assert drain.done() and store.mode is StoreMode.DEGRADED  # the timeout counted as outage
    assert isinstance(ConnectionFailure("x"), Exception)
    db.close()


# ------------------------------------------------------------------ review fixes (PR #23)


async def test_unauthorized_init_degrades_and_never_raises(tmp_path: Path) -> None:
    """Review 1: a readWrite-only (or revoked) user must never crash start-up (O-25)."""
    fake = FakeMongo()
    fake.server.deny = {"index_information": (13, "not authorized on newsengine")}
    db = LocalDB(tmp_path / "l.sqlite3")
    store, events = durable(fake, db, FakeClock(NOW))
    await store.init()  # no exception
    assert store.mode is StoreMode.DEGRADED
    assert [k for k, _ in events] == ["store_degraded"]
    assert "not authorized" in str(events[0][1]["error"])
    await store.add_alert(alert(1))  # the engine keeps working on the hot store
    fake.server.deny = {}
    assert await store.drain() == 1
    assert store.mode is StoreMode.MONGO
    db.close()


@pytest.mark.parametrize(
    ("code", "msg"),
    [
        (8000, "you are over your space quota, using 513 MB of 512 MB"),
        (13, "not authorized on newsengine to execute command insert"),
        (18, "Authentication failed."),
    ],
)
async def test_systemic_refusal_pauses_and_keeps_rows(tmp_path: Path, code: int, msg: str) -> None:
    """Review 2: auth revoked or quota exceeded pause draining; nothing goes dead."""
    fake = FakeMongo()
    db = LocalDB(tmp_path / "l.sqlite3")
    store, events = durable(fake, db, FakeClock(NOW))
    await store.init()
    fake.server.deny = {"insert_one": (code, msg)}
    for n in range(1, 4):
        await store.add_alert(alert(n))
    assert await store.drain() == 0
    assert store.outbox_depth() == 3 and store.dead == 0
    assert store.mode is StoreMode.DEGRADED and [k for k, _ in events] == ["store_degraded"]
    fake.server.deny = {}
    assert await store.drain() == 3
    assert [k for k, _ in events] == ["store_degraded", "store_recovered"]
    db.close()


async def test_per_document_error_goes_dead_and_replay_dead_requeues(tmp_path: Path) -> None:
    """Review 2: a validation error is about one row: dead-lettered, the queue moves on;
    ``db replay-dead`` puts it back once fixed."""
    from newsengine import cli
    from newsengine.store.durable import requeue_dead

    fake = FakeMongo()
    path = tmp_path / "local.sqlite3"
    db = LocalDB(path)
    store, _ = durable(fake, db, FakeClock(NOW))
    await store.init()
    fake.server.deny = {"insert_one": (121, "Document failed validation")}
    await store.add_alert(alert(1))
    await store.upsert_article(art(1))
    assert await store.drain() == 1  # the article went through
    assert store.dead == 1 and store.mode is StoreMode.MONGO
    fake.server.deny = {}
    assert requeue_dead(db) == 1
    assert store.dead_letters() == 0 and store.outbox_depth() == 1
    assert await store.drain() == 1
    assert [a.id for a in await remote_on(fake).alerts()] == ["al1"]
    db.close()
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert cli.replay_dead(s, str(tmp_path)) == 0
    assert cli.replay_dead(s, str(tmp_path / "nope")) == 2


async def test_dead_letters_in_a_row_pause(tmp_path: Path) -> None:
    """Review 2: an unknown error on row after row looks systemic: pause after a few."""
    fake = FakeMongo()
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, FakeClock(NOW))
    await store.init()
    fake.server.deny = {"insert_one": (2, "BadValue: something odd")}
    for n in range(1, 6):
        await store.add_alert(alert(n))
    await store.drain()
    assert store.dead == 2 and store.outbox_depth() == 3
    assert store.mode is StoreMode.DEGRADED
    db.close()


async def test_warm_up_retried_until_it_succeeds(tmp_path: Path) -> None:
    """Review 3: a failed warm-up is not marked done; the next drain warms again, so alerts
    Mongo already had are in the hot store (dedupe after a restart)."""
    fake = FakeMongo()
    seed = remote_on(fake)
    await seed.add_alert(alert(1))
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, FakeClock(NOW))
    fake.server.deny = {"find": (2, "transient read refusal")}
    await store.init()
    assert store.mode is StoreMode.DEGRADED and await store.hot.alerts() == []
    await store.drain()  # still refused: still not ready
    assert await store.hot.alerts() == []
    fake.server.deny = {}
    await store.drain()
    assert [a.id for a in await store.hot.alerts()] == ["al1"]
    assert await store.add_alert(alert(1, id="dup")) is False
    db.close()


async def test_init_uses_its_own_longer_timeout(tmp_path: Path) -> None:
    """Review 7: connect (index check + warm-up) may take longer than one hot-path call."""
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock, remote_timeout_s=5, init_timeout_s=60)
    real_init = store.remote.init

    async def slow_init() -> None:
        await clock.sleep(20)  # a slow Atlas link: 20 s for the index check
        await real_init()

    store.remote.init = slow_init  # type: ignore[method-assign]
    task = asyncio.create_task(store.init())
    await clock.run_until(NOW + timedelta(seconds=30))
    await task
    assert store.mode is StoreMode.MONGO and store._remote_ready
    store2, _ = durable(fake, db, clock, remote_timeout_s=5, init_timeout_s=10)
    store2.remote.init = slow_init  # type: ignore[method-assign]
    task = asyncio.create_task(store2.init())
    await clock.run_until(NOW + timedelta(seconds=60))
    await task
    assert store2.mode is StoreMode.DEGRADED  # past its own limit: degraded, no crash
    db.close()


async def test_evicted_alert_keys_still_dedupe(tmp_path: Path) -> None:
    """Review 5: an open story older than the hot window must not alert twice."""
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock, hot_window_h=24)
    await store.init()
    await store.add_alert(alert(1))
    await store.drain()
    clock.advance(4 * 86400)
    await store._maybe_evict()
    assert await store.hot.alerts() == []
    again = alert(1, id="later", created_at=clock.now(), updated_at=clock.now())
    assert again.dedupe_key == alert(1).dedupe_key
    assert await store.add_alert(again) is False  # refused before any push
    # the gates give a re-made alert the same id as the evicted row: still refused
    assert await store.add_alert(alert(1, created_at=clock.now())) is False
    assert store.outbox_depth() == 0
    # only a restore brings the evicted row back (read from Mongo for an update)
    assert await store.hot.restore_alert(alert(1)) is True
    db.close()


async def test_old_alert_keys_of_live_stories_survive_a_restart(tmp_path: Path) -> None:
    """A story alerted, stayed live past the hot window (its alert row was evicted), then the
    engine restarted. The warm-up only reads alerts inside the window, so the dedupe key has
    to be rebuilt from Mongo: the story must not alert a second time."""
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock, hot_window_h=24)
    await store.init()
    await store.upsert_story(story(1))
    await store.upsert_story(story(2))
    await store.add_alert(alert(1))
    await store.drain()
    clock.advance(4 * 86400)
    live = story(1).model_copy(update={"last_seen": clock.now() - timedelta(hours=1)})
    await store.upsert_story(live)  # s1 is still getting articles; s2 went quiet
    await store.drain()
    await store._maybe_evict()
    assert await store.hot.alerts() == []
    await store.close()
    db.close()

    db2 = LocalDB(tmp_path / "l.sqlite3")  # the restart: a new process, an empty hot store
    again, _ = durable(fake, db2, clock, hot_window_h=24)
    await again.init()
    await again.wait_for_recovery()
    assert await again.hot.alerts() == []  # the old row itself is outside the window
    dup = alert(1, id="later", created_at=clock.now(), updated_at=clock.now())
    assert dup.dedupe_key == alert(1).dedupe_key
    assert await again.add_alert(dup) is False  # refused before any push
    assert again.outbox_depth() == 0
    # another tier of the same story is a different key and still goes out
    digest = alert(1, id="digest", tier=Tier.DIGEST, created_at=clock.now(), updated_at=clock.now())
    assert await again.add_alert(digest) is True
    # the same id as the stored row (what the gates produce) is refused as well
    assert await again.add_alert(alert(1, created_at=clock.now())) is False
    # the evicted row itself can still come back (read from Mongo for an update)
    assert await again.hot.restore_alert(alert(1)) is True
    db2.close()


async def test_alert_keys_rebuilt_when_mongo_comes_back_after_a_degraded_start(
    tmp_path: Path,
) -> None:
    fake = FakeMongo()
    clock = FakeClock(NOW)
    seed = remote_on(fake)
    await seed.add_alert(alert(1))
    clock.advance(4 * 86400)
    live = story(1).model_copy(update={"last_seen": clock.now() - timedelta(hours=1)})
    await seed.upsert_story(live)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock, hot_window_h=24)
    fake.server.deny = {"find": (2, "transient read refusal")}
    await store.init()
    assert store.mode is StoreMode.DEGRADED
    fake.server.deny = {}
    await store.drain()  # warm-up retried, keys rebuilt
    dup = alert(1, id="later", created_at=clock.now(), updated_at=clock.now())
    assert await store.add_alert(dup) is False
    db.close()


@pytest.mark.parametrize("cache", ["cache_empty", "cache_loaded"])
async def test_alert_keys_are_kept_in_sqlite_and_pruned(tmp_path: Path, cache: str) -> None:
    """The local key copy outlives the hot store and Mongo, and is pruned after a month."""
    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock)
    await store.init()
    assert await store.add_alert(alert(1)) is True
    fake.server.down = True
    again, _ = durable(fake, db, clock)  # restart, Mongo down, row still in the outbox
    await again.init()
    assert [a.id for a in await again.hot.alerts()] == ["al1"]  # restored from the outbox
    assert await again.add_alert(alert(1, id="dup")) is False
    assert await again.drain() == 0  # offline maintenance must still copy the key
    assert again.outbox_depth() == 1
    db.execute_sync("DELETE FROM outbox")  # as if it had drained before the restart
    # O-79: the key copy alone (H1), or with PR #25's local alert cache still holding the row.
    if cache == "cache_empty":
        db.execute_sync("DELETE FROM recent_alerts")
    third, _ = durable(fake, db, clock)
    await third.init()
    await third.wait_for_recovery()
    if cache == "cache_empty":
        assert await third.hot.alerts() == []
    else:
        assert [a.id for a in await third.hot.alerts()] == ["al1"]  # from the cache
    assert await third.add_alert(alert(1)) is False  # same id, as the gates make it
    assert await third.add_alert(alert(1, id="dup")) is False
    assert third.outbox_depth() == 0
    clock.advance(31 * 86400)
    late, _ = durable(fake, db, clock)
    await late.init()
    assert await late.drain() == 0
    assert db.recovery.fetch_sync("SELECT k FROM kv WHERE k LIKE 'alertkey:%'") == []
    db.close()


async def test_replaying_an_unchanged_group_skips_recovery_writes(tmp_path: Path) -> None:
    from unittest.mock import patch

    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(FakeMongo(), db, FakeClock(NOW))
    await store.init()
    group = alert(
        1,
        kind=AlertKind.MARKET_WIDE,
        members=["NVDA", "AAPL", "MSFT"],
        direction="up",
        window_start=NOW,
    )
    assert await store.add_alert(group)
    assert await store.flush()
    await store.update_alert(group)
    with patch.object(db.recovery, "execute_sync", wraps=db.recovery.execute_sync) as execute:
        assert await store.flush()
    assert not any("INTO kv" in call.args[0] for call in execute.call_args_list)
    group.members.append("GOOGL")
    await store.update_alert(group)
    assert await store.flush()
    [saved] = await store._prune_groups()
    assert saved.members == group.members
    await store.close()
    db.close()


async def test_periodic_eviction_prunes_old_sqlite_keys(tmp_path: Path) -> None:
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(FakeMongo(), db, clock)
    await store.init()
    assert await store.add_alert(alert(1))
    clock.advance(31 * 86400)
    fresh = alert(2, created_at=clock.now(), updated_at=clock.now())
    assert await store.add_alert(fresh)
    assert await store.flush()
    await store._maybe_evict()
    assert db.recovery.fetch_sync("SELECT k FROM kv WHERE k LIKE 'alertkey:%'") == [
        ("alertkey:" + fresh.dedupe_key,)
    ]
    db.close()


@pytest.mark.parametrize("during_copy", [False, True])
async def test_shutdown_preserves_acknowledged_offline_copies(
    tmp_path: Path, during_copy: bool
) -> None:
    from unittest.mock import patch

    from newsengine.store.ingest import FUTURE_REJECTS_KEY, dump_rejects

    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock)
    await store.init()
    state = IngestState(key=FUTURE_REJECTS_KEY, cursor=dump_rejects({"future": NOW}))
    await store.set_ingest_state(state)
    group = alert(
        1,
        kind=AlertKind.MARKET_WIDE,
        members=["NVDA", "AAPL", "MSFT"],
        direction="up",
        window_start=NOW,
    )
    assert await store.add_alert(group)
    await store.upsert_article(art(1))
    if during_copy:
        copying = asyncio.Event()
        resume = asyncio.Event()
        remember = store._remember

        async def pause(row, *, local):
            copying.set()
            await resume.wait()
            await remember(row, local=local)

        with patch.object(store, "_remember", pause):
            draining = asyncio.create_task(store.drain())
            await asyncio.wait_for(copying.wait(), timeout=5)
            draining.cancel()
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await draining
        assert store.outbox_depth() == 0
    else:
        with (
            patch.object(store.remote, "upsert_article", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            await store.drain()
        assert store.outbox_depth() == 1
    await store.close()
    assert store.outbox_depth() == 0
    fake.server.down = True
    offline, _ = durable(fake, db, clock)
    await offline.init()
    await offline.wait_for_recovery()
    recovered = await offline.get_ingest_state(FUTURE_REJECTS_KEY)
    assert recovered is not None and recovered.cursor == state.cursor
    assert await offline.alerts() == [group]
    assert not await offline.add_alert(group.model_copy(update={"id": "repeat"}))
    await offline.close()
    db.close()


@pytest.mark.parametrize("statement", ["INSERT", "DELETE"])
async def test_cancel_during_reject_write_keeps_queue_and_offline_copy(
    tmp_path: Path, statement: str
) -> None:
    from unittest.mock import patch

    from newsengine.store.ingest import FUTURE_REJECTS_KEY, dump_rejects

    fake = FakeMongo()
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock)
    await store.init()
    state = IngestState(key=FUTURE_REJECTS_KEY, cursor=dump_rejects({"future": NOW}))
    if statement == "DELETE":
        await store.set_ingest_state(state)
    committed = asyncio.Event()
    resume = asyncio.Event()
    execute = db.recovery.execute

    async def pause(sql, params=()):
        changed = await execute(sql, params)
        if sql.lstrip().startswith(statement) and "outbox" in sql:
            committed.set()
            await resume.wait()
        return changed

    with patch.object(db.recovery, "execute", pause):
        task = asyncio.create_task(
            store.set_ingest_state(state) if statement == "INSERT" else store.drain()
        )
        await asyncio.wait_for(committed.wait(), timeout=5)
        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert store.outbox_depth() == (1 if statement == "INSERT" else 0)
    assert await store.flush()
    await store.close()
    fake.server.down = True
    offline, _ = durable(fake, db, clock)
    await offline.init()
    await offline.wait_for_recovery()
    assert await offline.get_ingest_state(FUTURE_REJECTS_KEY) == state
    await offline.close()
    db.close()


async def test_future_rejects_seen_offline_merge_with_mongo_on_recovery(tmp_path: Path) -> None:
    """Review round 1, finding 3 (store side): a degraded start wrote its own reject row;
    the warm-up adds Mongo's entries to it and queues the merged row."""
    from newsengine.store.ingest import FUTURE_REJECTS_KEY, dump_rejects, parse_rejects

    fake = FakeMongo()
    clock = FakeClock(NOW)
    seed = remote_on(fake)
    await seed.set_ingest_state(
        IngestState(key=FUTURE_REJECTS_KEY, cursor=dump_rejects({"old": NOW, "both": NOW}))
    )
    db = LocalDB(tmp_path / "l.sqlite3")
    store, _ = durable(fake, db, clock)
    fake.server.down = True
    await store.init()
    assert await store.get_ingest_state(FUTURE_REJECTS_KEY) is None
    later = NOW + timedelta(hours=1)
    await store.set_ingest_state(
        IngestState(key=FUTURE_REJECTS_KEY, cursor=dump_rejects({"new": later, "both": later}))
    )
    fake.server.down = False
    await store.drain()
    want = {"old": NOW, "new": later, "both": later}
    got = await store.get_ingest_state(FUTURE_REJECTS_KEY)
    assert got is not None and parse_rejects(got.cursor) == want
    await store.drain()
    kept = await seed.get_ingest_state(FUTURE_REJECTS_KEY)
    assert kept is not None and parse_rejects(kept.cursor) == want
    db.close()
