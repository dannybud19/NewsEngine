"""Cold starts across the SQLite, snapshot and Mongo boundaries (D-02, O-25, O-67)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from newsengine.api.app import create_app
from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.engine.pipeline import PRICE_WATERMARK_KEY
from newsengine.localdb import LocalDB
from newsengine.models import DigestReason, IngestState, LatestPrice, Session, Tier
from newsengine.store.durable import DurableStore
from newsengine.store.memory import InMemoryStore
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, make_engine
from tests.unit.engine.test_duplicates import DAY, _market, uk
from tests.unit.store.test_durable import NOW, alert, durable, remote_on


@pytest.mark.parametrize("outage", [False, True])
async def test_stale_patch_after_digest_does_not_redeliver(tmp_path: Path, outage: bool) -> None:
    fake = FakeMongo()
    path = tmp_path / "outbox.sqlite3"
    delivered = NOW + timedelta(minutes=2)
    clock = FakeClock(delivered)
    db = LocalDB(path)
    first, _ = durable(fake, db, clock)
    await first.init()
    row = alert(1, tier=Tier.DIGEST_PRIORITY, deferred=True)
    await first.add_alert(row)
    eng = make_engine(clock, FakeMarket(clock), store=first)
    assert (await eng.build_digest(DigestReason.RESTART)).alert_ids == ["al1"]
    assert await first.flush()
    assert not row.delivered
    row.reason = "late reason"
    row.updated_at = delivered + timedelta(seconds=5)
    await first.update_alert(row)
    assert first.outbox_depth() == 1
    db.close()  # crash before the patch drains
    eng.localdb.close()
    await eng.providers.aclose()

    clock = FakeClock(NOW + timedelta(minutes=10))
    db = LocalDB(path)
    store, _ = durable(fake, db, clock)
    resumed = make_engine(clock, FakeMarket(clock), store=store)
    fake.down = outage
    await resumed.start()
    await clock.run_until(clock.now() + timedelta(seconds=5))
    try:
        if outage:
            await clock.run_until(clock.now() + timedelta(minutes=2))
            assert resumed.running and not await store.ping()
            assert await bus_events(resumed, "digest") == []
            assert resumed.gates.alerts[row.id].delivered["digest"] == delivered
            fake.down = False
            await clock.run_until(clock.now() + timedelta(minutes=2))
        assert await bus_events(resumed, "digest") == []
        hot = (await store.hot.alerts())[0]
        assert hot.reason == row.reason
        assert hot.delivered["digest"] == delivered
        assert resumed.gates.alerts[row.id].delivered["digest"] == delivered
        assert (await store.remote.alerts())[0].delivered["digest"] == delivered
    finally:
        await resumed.stop()
        db.close()


async def test_failed_connect_cannot_rollback_newer_mongo_rows(tmp_path: Path) -> None:
    fake = FakeMongo()
    remote = remote_on(fake)
    old = LatestPrice(symbol="NVDA", price=180, as_of=NOW, source="f", session=Session.REGULAR)
    latest = old.model_copy(update={"price": 213.0, "as_of": NOW + timedelta(seconds=10)})
    watermark = IngestState(key=PRICE_WATERMARK_KEY, watermark=latest.as_of)
    await remote.set_latest(latest)
    await remote.set_ingest_state(watermark)
    clock = FakeClock(NOW + timedelta(seconds=15))
    market = FakeMarket(clock)
    market.down = True
    db = LocalDB(":memory:")
    store, _ = durable(fake, db, clock)
    eng = make_engine(clock, market, store=store, state_dir=tmp_path)
    await eng.snapshot.save(
        {
            "latest": [old.model_dump(mode="json")],
            "ingest": [watermark.model_copy(update={"watermark": NOW}).model_dump(mode="json")],
            "last_price_poll": NOW,
        }
    )
    fake.down = True
    await eng.start()
    await clock.run_until(clock.now() + timedelta(seconds=5))
    assert not await store.ping()
    assert await store.hot.latest("NVDA") == old
    assert store.outbox_depth() == 0
    fake.down = False
    await clock.run_until(clock.now() + timedelta(minutes=2))
    try:
        assert await store.ping()
        for source in (remote, store.hot):
            assert (await source.latest("NVDA")).price == 213
            assert (await source.get_ingest_state(PRICE_WATERMARK_KEY)).watermark == latest.as_of
        assert eng.last_price_poll == latest.as_of
    finally:
        await eng.stop()
        db.close()


async def test_mongo_only_interrupt_is_not_republished_after_degraded_start(tmp_path: Path) -> None:
    clock = FakeClock(uk(*DAY, 14, 56))
    fake = FakeMongo()
    db = LocalDB(":memory:")
    first, _ = durable(fake, db, clock)
    eng = make_engine(clock, _market(clock), store=first)
    await eng.start()
    await clock.run_until(uk(*DAY, 15, 3))
    [original] = await bus_events(eng, "alert")
    await eng.stop()
    db.close()
    remote = remote_on(fake)
    [prior] = await remote.alerts()
    assert prior.id == original.payload["id"]

    fake.down = True
    db = LocalDB(":memory:")
    store, _ = durable(fake, db, clock)
    resumed = make_engine(clock, _market(clock), store=store, state_dir=tmp_path)
    await resumed.start()
    await clock.run_until(uk(*DAY, 15, 8))
    assert not await store.ping()
    during = await bus_events(resumed, "alert")
    fake.down = False
    await clock.run_until(uk(*DAY, 15, 12))
    try:
        assert during == [] and await bus_events(resumed, "alert") == []
        assert await store.ping()
        assert resumed.book.state("NVDA").move_day == pytest.approx(4.5)
        assert original.payload["id"] in resumed.gates.alerts
        [saved] = await remote.alerts()
        assert saved.created_at == prior.created_at
    finally:
        await resumed.stop()
        db.close()


@pytest.mark.parametrize("source", ["snapshot", "log", "both"])
async def test_local_alert_visible_before_connect_without_outbox(
    tmp_path: Path, source: str
) -> None:
    clock = FakeClock(NOW + timedelta(minutes=2))
    log = MemoryEventLog()
    row = alert(1)
    first = make_engine(clock, FakeMarket(clock), state_dir=tmp_path, event_log=log)
    await first.start(run_children=False)
    if source in ("snapshot", "both"):
        first.gates.rebuild_from_alerts([row], row.session_day)
    if source in ("log", "both"):
        await first.bus.publish("alert", row.model_dump(mode="json"))
    await first.stop()
    entered = asyncio.Event()

    class Stalled(InMemoryStore):
        async def init(self) -> None:
            entered.set()
            await asyncio.Event().wait()

    db = LocalDB(":memory:")
    store = DurableStore(Stalled(), InMemoryStore(), db, clock)
    eng = make_engine(clock, FakeMarket(clock), store=store, state_dir=tmp_path, event_log=log)
    await eng.start()
    await asyncio.wait_for(entered.wait(), 1)
    try:
        app = create_app(eng.settings, engine=eng)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as c:
            rows = (await c.get("/alerts")).json()["items"]
            ticker = (await c.get("/tickers/NVDA")).json()
        assert [r["id"] for r in rows] == [row.id]
        assert ticker["last_alert"]["id"] == row.id
        assert store.outbox_depth() == 0
    finally:
        await eng.stop()
        db.close()


async def test_api_stays_local_during_close_seeding() -> None:
    clock = FakeClock(NOW + timedelta(minutes=2))
    seeding = asyncio.Event()
    release = asyncio.Event()

    class Stalled(InMemoryStore):
        async def bars(self, *args: Any, **kwargs: Any) -> Any:
            seeding.set()
            await release.wait()
            return []

        async def alerts(self, *args: Any, **kwargs: Any) -> Any:
            if seeding.is_set():
                await release.wait()
            return await super().alerts(*args, **kwargs)

    remote = Stalled()
    await remote.add_alert(alert(1))
    db = LocalDB(":memory:")
    store = DurableStore(remote, InMemoryStore(), db, clock)
    eng = make_engine(clock, FakeMarket(clock), store=store)
    await eng.start()
    await asyncio.wait_for(seeding.wait(), 1)
    try:
        app = create_app(eng.settings, engine=eng)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as c:
            response = await asyncio.wait_for(c.get("/alerts"), 1)
            assert response.json()["items"][0]["id"] == "al1"
            assert (await asyncio.wait_for(c.get("/digest"), 1)).status_code == 200
        assert not release.is_set()
    finally:
        release.set()
        await eng.stop()
        db.close()


@pytest.mark.parametrize("hanging", [False, True])
async def test_outage_at_start_still_publishes_and_drains(tmp_path: Path, hanging: bool) -> None:
    clock = FakeClock(NOW)
    first = make_engine(clock, FakeMarket(clock), state_dir=tmp_path)
    await first.start(run_children=False)
    await first.poll_prices()
    await first.stop()

    fake = FakeMongo()
    db = LocalDB()
    store, _ = durable(fake, db, clock)
    remote = remote_on(fake)
    await remote.add_alert(
        alert(1, tier=Tier.DIGEST_PRIORITY, deferred=True, delivered={"digest": NOW})
    )
    await remote.add_alert(alert(2, tier=Tier.DIGEST_PRIORITY, deferred=True))
    release = asyncio.Event()
    init = store.remote.init

    async def stalled() -> None:
        await release.wait()
        await init()

    if hanging:
        store.remote.init = stalled  # type: ignore[method-assign]
    else:
        fake.down = True
    market = FakeMarket(clock)
    market.set_move("NVDA", NOW + timedelta(minutes=3), 4.5)
    market.set_move("NVDA", NOW + timedelta(minutes=8), 0.0)
    eng = make_engine(clock, market, store=store, state_dir=tmp_path)
    await eng.start()
    try:
        await clock.run_until(NOW + timedelta(seconds=30))
        assert not market.requests and (await eng.read_store.latest("NVDA")).price == 180
        await clock.run_until(NOW + timedelta(seconds=62))
        assert eng.running and market.requests
        assert eng.supervisor.status()["prices"]["running"]
        assert eng.supervisor.status()["news"]["running"]
        await clock.run_until(NOW + timedelta(minutes=10))
        assert eng.last_price_poll > NOW + timedelta(minutes=8)
        assert eng.book.state("NVDA").price == 180
        assert store.outbox_depth() and not await store.ping()
        [push] = await bus_events(eng, "alert")
        assert push.payload["tickers"] == ["NVDA"]
        assert push.ts < NOW + timedelta(minutes=8)
        fake.down = False
        release.set()
        await clock.run_until(NOW + timedelta(minutes=13))
        assert await store.ping() and store.outbox_depth() == store.dead == 0
        assert eng.gates.alerts["al1"].delivered == {"digest": NOW}
        assert {a.id for a in await remote.alerts()} == {"al1", "al2", push.payload["id"]}
        [digest] = await bus_events(eng, "digest")
        assert digest.payload["alert_ids"] == ["al2"]
        assert await bus_events(eng, "alert") == [push]
    finally:
        await eng.stop()
        db.close()


async def test_empty_local_start_can_alert_on_new_crossing() -> None:
    clock = FakeClock(NOW)
    fake = FakeMongo()
    fake.down = True
    db = LocalDB()
    store, _ = durable(fake, db, clock, init_timeout_s=5)
    market = FakeMarket(clock)
    market.set_move("NVDA", NOW, 4.5)
    market.set_move("AAPL", NOW + timedelta(minutes=1), 4.5)
    eng = make_engine(clock, market, store=store)
    await eng.start()
    try:
        await clock.run_until(NOW + timedelta(seconds=10))
        assert eng.last_price_poll is not None
        await clock.run_until(NOW + timedelta(minutes=5))
        [push] = await bus_events(eng, "alert")
        assert push.payload["tickers"] == ["AAPL"]
        assert not await store.ping()
    finally:
        await eng.stop()
        db.close()


@pytest.mark.parametrize("recover_after_s", [5, 75])
async def test_full_snapshot_failed_poll_keeps_newer_mongo_quote(
    tmp_path: Path, recover_after_s: int
) -> None:
    fake = FakeMongo()
    db = LocalDB()
    clock = FakeClock(NOW)
    first, _ = durable(fake, db, clock)
    market = FakeMarket(clock)
    market.set_move("NVDA", NOW + timedelta(minutes=1), 1.5)
    eng = make_engine(clock, market, store=first, state_dir=tmp_path)
    await eng.start(run_children=False)
    await eng.poll_prices()
    await eng.save_snapshot()
    assert eng.book.state("NVDA").price == 180
    clock.advance(66)
    latest_time = clock.now()
    await eng.poll_prices()
    assert await first.flush()
    remote = remote_on(fake)
    assert (await remote.latest("NVDA")).price == 182.70
    # Crash before saving a second snapshot.
    await eng.providers.aclose()
    eng.localdb.close()
    db.close()

    db = LocalDB()
    store, _ = durable(fake, db, clock)
    offline = FakeMarket(clock)
    offline.down = True
    fake.down = True
    resumed = make_engine(clock, offline, store=store, state_dir=tmp_path)
    await resumed.start()
    try:
        await clock.run_until(latest_time + timedelta(seconds=recover_after_s))
        assert resumed.book.state("NVDA").price == 180
        fake.down = False
        await clock.run_until(clock.now() + timedelta(minutes=2))
        assert await store.ping() and offline.requests
        assert await resumed.price_poller.tick(clock.now()) == []
        assert await store.flush()
        for source in (remote, store.hot):
            quote = await source.latest("NVDA")
            assert (quote.price, quote.as_of) == (182.70, latest_time)
            assert (await source.get_ingest_state(PRICE_WATERMARK_KEY)).watermark == latest_time
        state = resumed.book.state("NVDA")
        assert (state.price, state.observed_at) == (182.70, latest_time)
        assert resumed.last_price_poll == latest_time
    finally:
        await resumed.stop()
        db.close()


async def test_drained_alert_keys_survive_without_snapshot_or_log(tmp_path: Path) -> None:
    clock = FakeClock(NOW + timedelta(minutes=2))
    fake = FakeMongo()
    path = tmp_path / "local.sqlite3"
    db = LocalDB(path)
    first, _ = durable(fake, db, clock)
    await first.init()
    row = alert(1)
    assert await first.add_alert(row)
    assert await first.flush()
    db.close()
    fake.down = True
    db = LocalDB(path)
    store, _ = durable(fake, db, clock)
    await store.init_local()
    try:
        assert not await store.add_alert(alert(1, id="second"))
        assert [a.id for a in await store.hot.alerts()] == [row.id]
    finally:
        db.close()


async def test_outage_queue_cannot_overwrite_newer_remote_state() -> None:
    fake = FakeMongo()
    remote = remote_on(fake)
    latest = LatestPrice(
        symbol="NVDA", price=182.70, as_of=NOW, source="f", session=Session.REGULAR
    )
    watermark = IngestState(key="news:finnhub", watermark=NOW)
    await remote.set_latest(latest)
    await remote.set_ingest_state(watermark)
    row = alert(1, delivered={"digest": NOW})
    await remote.add_alert(row)
    fake.down = True
    db = LocalDB()
    store, _ = durable(fake, db, FakeClock(NOW))
    await store.init()
    old = NOW - timedelta(minutes=1)
    stale_price = latest.model_copy(update={"as_of": old, "price": 180.0})
    stale_state = watermark.model_copy(update={"watermark": old})
    await store.set_latest(stale_price)
    await store.set_ingest_state(stale_state)
    patch = row.model_copy(update={"delivered": {}, "reason": "stale", "updated_at": old})
    await store.add_alert(patch)
    await store.update_alert(patch)
    assert store.outbox_depth() == 4
    fake.down = False
    assert await store.flush()
    await store.set_latest(stale_price)
    await store.set_ingest_state(stale_state)
    assert await store.flush()
    for source in (remote, store.hot):
        assert await source.latest("NVDA") == latest
        assert await source.get_ingest_state(watermark.key) == watermark
        assert await source.alerts() == [row]
    db.close()


async def test_local_log_digest_prevents_degraded_redelivery() -> None:
    """Pre-cache SQLite logs can have the original deferred row plus a later digest."""
    delivered = NOW + timedelta(minutes=2)
    clock = FakeClock(delivered)
    log = MemoryEventLog()
    first = make_engine(clock, FakeMarket(clock), event_log=log)
    row = alert(1, tier=Tier.DIGEST_PRIORITY, deferred=True)
    await first.store.add_alert(row)
    await first.bus.publish("alert_deferred", row.model_dump(mode="json"))
    await first.build_digest(DigestReason.RESTART)
    await first.stop()
    clock.advance(480)
    fake = FakeMongo()
    fake.down = True
    db = LocalDB()
    store, _ = durable(fake, db, clock)
    resumed = make_engine(clock, FakeMarket(clock), store=store, event_log=log)
    await resumed.start()
    try:
        await clock.run_until(clock.now() + timedelta(minutes=2))
        assert resumed.running
        assert len(await bus_events(resumed, "digest")) == 1
        assert resumed.gates.alerts[row.id].delivered["digest"] == delivered
    finally:
        await resumed.stop()
        db.close()
