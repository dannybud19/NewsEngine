"""Delivery evidence, startup maintenance and store acceptance under faults."""

import argparse
import asyncio
import json
import sqlite3
import time
from datetime import timedelta
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import pytest
from pymongo.errors import ConnectionFailure

from newsengine.bus.log import SqliteEventLog
from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.store.durable import DurableStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, et, make_engine
from tests.fakes.prices import quote
from tests.unit.cluster.helpers import make_article
from tests.unit.engine.test_group_parity import DAY, poll_group
from tests.unit.engine.test_publication import ORDER, durable, settings
from tests.unit.engine.test_storage_parity import delivery, primary


async def apple_group(path, operation, sign, trigger, order, *, reload=False):
    clock = FakeClock(et(*DAY, 10))
    async with durable(path, FakeMongo(), clock, settings(order, trigger), sql_log=True) as engine:
        prices = dict.fromkeys(order, 100 + sign * (trigger + 0.5))
        await poll_group(engine, clock, dict.fromkeys(order, 100), 1)
        await poll_group(engine, clock, {**prices, "MSFT": 100}, 2)
        db = engine.store.localdb
        execute = db.execute_sync
        faults = []

        def fail(sql, params=()):
            if not faults and "INTO outbox" in sql and params[1] == operation:
                row = json.loads(params[2])
                if row["kind"] == "news_and_move" and row["seq"] is None:
                    faults.append(row["tickers"])
                    raise sqlite3.OperationalError("Apple write")
            return execute(sql, params)

        with patch.object(db, "execute_sync", fail):
            for outlet, verb in (("reuters", "to acquire"), ("bloomberg", "agrees to buy")):
                title = f"Oracle {verb} Apple for $400 billion"
                article = make_article(title, "AAPL", clock.now(), outlet=outlet)
                try:
                    await engine.on_news([article])
                except sqlite3.OperationalError as exc:
                    assert str(exc) == "Apple write"
                if outlet == "reuters":
                    clock.advance(2)
        assert faults == ([["AAPL"]] if operation else [])
        if reload:
            await engine._rehydrate_alerts()
        await poll_group(engine, clock, prices, 3)
        updates = await bus_events(engine, "alert_updated")
        if operation:
            assert any(e.payload["tickers"] == ["AAPL"] for e in updates)
        return await bus_events(engine, "alert", "alert_deferred")


@pytest.mark.parametrize("reload", [False, True])
@pytest.mark.parametrize("operation", ["add_alert", "update_alert", None])
@pytest.mark.parametrize("trigger", [3, 4])
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("order", [ORDER, ("NVDA", "MSFT", "AAPL")])
async def test_only_a_push_can_cover_apple(tmp_path, operation, trigger, sign, order, reload):
    events = await apple_group(tmp_path / "db", operation, sign, trigger, order, reload=reload)
    *earlier, group = events
    assert [e.payload["tickers"] for e in earlier] == ([] if operation else [["AAPL"]])
    assert group.type == "alert" and group.ts == et(*DAY, 10, 3, 2)
    assert group.payload["kind"] == "market_wide"
    expected = set(order) if operation else {"MSFT", "NVDA"}
    assert set(group.payload["members"]) == set(group.payload["tickers"]) == expected
    assert ("shown separately" in group.payload["reason"]) == (not operation)


WRITES = ("insert", "compose", "sequence")
YIELD_FAULTS = ("slow", "fail", "cancel", "control")


async def yielding_poll(path, backend, fault, stage):
    clock = FakeClock(et(*DAY, 10))
    cfg = settings(("AAPL",), 4)
    fake = FakeMongo()
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
    db = LocalDB(path)
    store = remote if backend == "mongo" else DurableStore(remote, InMemoryStore(), db, clock)
    engine = make_engine(clock, FakeMarket(clock), store=store, cfg=cfg)
    await engine.start(run_children=False)
    try:
        await poll_group(engine, clock, {"AAPL": 100}, 1)
        price = {"AAPL": 104.5}
        await poll_group(engine, clock, price, 2)
        entered = asyncio.Event()
        release = asyncio.Event()
        target = remote._coll("alerts") if backend == "mongo" else store.hot
        if stage == "insert":
            name = "insert_one" if backend == "mongo" else "add_alert"
        else:
            name = "update_one" if backend == "mongo" else "update_alert"
        write = getattr(target, name)
        error = ConnectionFailure if backend == "mongo" else sqlite3.OperationalError
        count = 0

        async def pause(*args, **kwargs):
            nonlocal count
            count += 1
            if count == (2 if stage == "sequence" else 1):
                entered.set()
                await release.wait()
                if fault == "fail":
                    raise error("alert write failed")
            return await write(*args, **kwargs)

        with patch.object(target, name, pause):
            poll = asyncio.create_task(poll_group(engine, clock, price, 1))
            await asyncio.wait_for(entered.wait(), timeout=3)
            if fault == "cancel":
                poll.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await poll
            else:
                if fault == "slow":
                    clock.advance(5)
                release.set()
                if fault == "fail":
                    with pytest.raises(error):
                        await poll
                else:
                    await poll
            if fault in ("fail", "cancel"):
                if stage == "insert":
                    assert not await store.alerts()
                clock.advance(60)
        await poll_group(engine, clock, price, 3)
        await poll_group(engine, clock, {"AAPL": 100}, 3)
        return await bus_events(engine, "alert", "alert_deferred")
    finally:
        await engine.stop()
        db.close()


@pytest.mark.parametrize("backend", ["mongo", "durable"])
@pytest.mark.parametrize("fault", YIELD_FAULTS)
@pytest.mark.parametrize("stage", WRITES)
async def test_unaccepted_attempt_cannot_send_later(tmp_path, backend, fault, stage):
    events = await yielding_poll(tmp_path / "db", backend, fault, stage)
    expected = []
    if stage == "sequence" or fault in ("slow", "control"):
        delay = 5 if fault == "slow" and stage != "sequence" else 0
        expected.append(("alert", et(*DAY, 10, 3, delay), ["AAPL"]))
    assert [(e.type, e.ts, e.payload["tickers"]) for e in events] == expected


async def first_poll(engine, clock, *, repeated=False):
    engine._catchup = None
    now = clock.now()
    engine.book.update(quote(100, now, pc=100, pc_date=now.date() - timedelta(days=1)))
    reports = primary(
        "first",
        now,
        [
            ("reuters", "Microsoft to buy Nvidia", 3 / 3600 if repeated else 0),
            ("bloomberg", "Microsoft agrees to buy Nvidia", 0),
        ],
    )
    engine.news_poller.primaries = [reports]
    engine.news_poller.media_chain.providers = []
    await engine.on_news(await engine.news_poller.tick(now), now)
    reports.get_news.assert_awaited_once()
    return await bus_events(engine, "alert", "alert_deferred")


STARTUP = {
    "expire": "DELETE ON kv WHEN old.k LIKE 'alertkey:%'",
    "expire_group": "DELETE ON kv WHEN old.k LIKE 'alertgroup:%'",
    "cursor": "INSERT ON kv WHEN new.k='poller:future_rejects'",
    "warm_key": "INSERT ON kv WHEN new.k LIKE 'alertkey:%'",
    "warm_group": "INSERT ON kv WHEN new.k LIKE 'alertgroup:%'",
    "pending": "INSERT ON kv WHEN new.k LIKE 'alertkey:%'",
}
FAULTS = ("slow", "fail", "cancel")


async def startup(path, site, fault):
    start = et(*DAY, 12, 59, 57)
    age = 37 if site.startswith("expire") else 0
    clock = FakeClock(et(*DAY, 10) - timedelta(days=age))
    fake = FakeMongo()
    cfg = settings(ORDER if site.endswith("group") else ("AAPL", "NVDA"), 4)
    async with durable(path, fake, clock, cfg) as engine:
        if site == "cursor":
            provider = primary("first", clock.now(), [("cnbc", "Nvidia earnings", 3)])
            await engine.news_poller.ingest(await provider.get_news())
        else:
            prices = dict.fromkeys(ORDER, 104.5) if site.endswith("group") else {"AAPL": 104.5}
            if site == "pending":
                fake.down = True
            await poll_group(engine, clock, prices, 5)
        assert await engine.store.flush() is (site != "pending")
    fake.down = False
    clock = FakeClock(start)
    db = LocalDB(path)
    store = DurableStore(
        MongoStore("mongodb://fake", "newsengine", client_factory=fake),
        InMemoryStore(),
        db,
        clock,
        hot_window_h=24,
        tickers=cfg.symbols,
    )
    engine = make_engine(
        clock, FakeMarket(clock), store=store, cfg=cfg, event_log=SqliteEventLog(db)
    )
    recovery = getattr(store, "recovery", None)
    entered = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def stall():
        loop.call_soon_threadsafe(entered.set)
        if fault == "slow" and site in ("cursor", "expire"):
            time.sleep(5)
        assert release.wait(10)
        if fault != "slow":
            raise sqlite3.OperationalError("maintenance failed")

    if recovery:
        recovery._conn.create_function("stall", 0, stall)
        if site in ("warm_group", "warm_key", "pending"):
            recovery.execute_sync("DELETE FROM kv")
        statement = STARTUP[site]
        recovery.execute_sync(
            f"CREATE TEMP TRIGGER stall BEFORE {statement} BEGIN SELECT stall(); END"
        )

    async def start_and_drain():
        await engine.start(run_children=False)
        return asyncio.create_task(store.drain())

    starting = asyncio.create_task(start_and_drain())
    try:
        if recovery:
            await asyncio.wait_for(entered.wait(), timeout=3)
        draining = await asyncio.wait_for(asyncio.shield(starting), timeout=1)
        events = await asyncio.wait_for(first_poll(engine, clock), timeout=2)
        if recovery:
            assert not draining.done()
        clock.advance(5)
        if fault == "cancel" and recovery:
            draining.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await draining
        else:
            release.set()
            await draining
        return events
    finally:
        release.set()
        draining = await starting
        await asyncio.gather(draining, return_exceptions=True)
        await engine.stop()
        db.close()


@pytest.mark.parametrize("site", list(STARTUP))
@pytest.mark.parametrize("fault", FAULTS)
async def test_startup_maintenance_cannot_block_first_poll(tmp_path, site, fault):
    events = await startup(tmp_path / "db", site, fault)
    assert [(e.type, e.ts, e.payload["kind"], e.payload["tickers"]) for e in events] == [
        ("alert", et(*DAY, 12, 59, 57), "critical_news", ["NVDA"])
    ]


async def test_cancelled_private_writer_cannot_cancel_drain_or_shutdown(tmp_path):
    clock = FakeClock(et(*DAY, 10))
    async with durable(tmp_path / "db", FakeMongo(), clock, settings()) as engine:
        store = engine.store
        entered = asyncio.Event()
        release = asyncio.Event()
        execute = store.recovery.execute

        async def pause(sql, params):
            entered.set()
            await release.wait()
            return await execute(sql, params)

        with patch.object(store.recovery, "execute", pause):
            first = primary("first", clock.now(), [("cnbc", "Nvidia earnings", 3)])
            await engine.news_poller.ingest(await first.get_news())
            await asyncio.wait_for(entered.wait(), timeout=2)
            writer = store._reject_writer
            writer.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await writer
        assert await store.flush()
        await engine.stop()
        assert not engine.running


async def direct_reject(fault):
    clock = FakeClock(et(*DAY, 12, 59, 55))
    store = MongoStore("mongodb://fake", "newsengine", client_factory=FakeMongo())
    engine = make_engine(clock, FakeMarket(clock), store=store, cfg=settings(("NVDA",), 4))
    await engine.start(run_children=False)
    entered = asyncio.Event()
    release = asyncio.Event()
    write = store.set_ingest_state

    async def pause(state):
        if state.key == "poller:future_rejects":
            entered.set()
            await release.wait()
            if fault == "fail":
                raise sqlite3.OperationalError("direct save failed")
        await write(state)

    with patch.object(store, "set_ingest_state", pause):
        first = primary("first", clock.now(), [("cnbc", "Nvidia results", 5)])
        ingest = asyncio.create_task(engine.news_poller.ingest(await first.get_news()))
        try:
            if hasattr(engine.news_poller, "save_rejects"):
                await asyncio.wait_for(entered.wait(), timeout=2)
            assert await asyncio.wait_for(asyncio.shield(ingest), timeout=1) == []
            clock.advance(2)
            events = await first_poll(engine, clock)
            clock.advance(3)
            if fault == "cancel" and entered.is_set():
                store._reject_writer.cancel()
            return events
        finally:
            release.set()
            await ingest
            await engine.stop()


@pytest.mark.parametrize("fault", FAULTS)
async def test_yielding_reject_save_allows_next_poll(fault):
    [event] = await direct_reject(fault)
    assert (event.type, event.ts, event.payload["kind"]) == (
        "alert",
        et(*DAY, 12, 59, 57),
        "critical_news",
    )


@pytest.mark.parametrize("fault", FAULTS)
async def test_snapshot_reject_save_cannot_hold_first_poll(tmp_path, fault):
    clock = FakeClock(et(*DAY, 10))
    cfg = settings(("NVDA",), 4)
    seed = make_engine(clock, FakeMarket(clock), cfg=cfg, state_dir=tmp_path)
    await seed.start(run_children=False)
    first = primary("first", clock.now(), [("cnbc", "Nvidia results", 3)])
    [item] = await first.get_news()
    assert await seed.news_poller.ingest([item]) == []
    await seed.stop()
    clock.advance(3 * 3600 - 3)
    store = MongoStore("mongodb://fake", "newsengine", client_factory=FakeMongo())
    engine = make_engine(clock, FakeMarket(clock), store=store, cfg=cfg, state_dir=tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    write = store.set_ingest_state

    async def pause(state):
        if state.key == "poller:future_rejects":
            entered.set()
            await release.wait()
            if fault == "fail":
                raise sqlite3.OperationalError("snapshot cursor failed")
        await write(state)

    with patch.object(store, "set_ingest_state", pause):
        startup_task = asyncio.create_task(engine.start(run_children=False))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await asyncio.wait_for(asyncio.shield(startup_task), timeout=1)
            assert not await engine.news_poller.ingest([item])
            [event] = await first_poll(engine, clock)
            assert (event.type, event.ts) == ("alert", et(*DAY, 12, 59, 57))
            clock.advance(5)
            if fault == "cancel":
                store._reject_writer.cancel()
        finally:
            release.set()
            await asyncio.gather(startup_task, return_exceptions=True)
            await engine.stop()


async def repeated_url(path, *, failed):
    clock = FakeClock(et(*DAY, 10))
    args = (path, FakeMongo(), clock, settings(("NVDA",), 4))
    async with durable(*args) as engine:
        recovery = getattr(engine.store, "recovery", None)
        if failed and recovery:
            recovery.execute_sync(
                "CREATE TEMP TRIGGER reject BEFORE INSERT ON outbox "
                "BEGIN SELECT RAISE(ABORT, 'reject failed'); END"
            )
        provider = primary("first", clock.now(), [("reuters", "Microsoft to buy Nvidia", 3)])
        assert not await engine.news_poller.ingest(await provider.get_news())
        assert await engine.store.flush()
        if recovery:
            state = await engine.store.get_ingest_state("poller:future_rejects")
            assert (state is None) == failed
    clock.advance(3 * 3600 - 3)
    async with durable(*args) as engine:
        events = await first_poll(engine, clock, repeated=True)
        [story] = engine.clusterer.stories("NVDA")
        return events, len(story.article_ids)


@pytest.mark.parametrize("failed", [False, True])
async def test_only_persisted_rejection_prevents_confirmation(tmp_path, failed):
    events, sources = await repeated_url(tmp_path / "db", failed=failed)
    if failed:
        assert sources == 2
        [push] = events
        assert (push.type, push.ts, push.payload["corroboration"]) == (
            "alert",
            et(*DAY, 12, 59, 57),
            "confirmed",
        )
    else:
        assert sources == 1 and not events


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("lose_apple", [False, True])
async def test_group_update_keeps_same_poll_push_after_mongo_restart(tmp_path, sign, lose_apple):
    order = ("AAPL", "MSFT", "NVDA", "GOOGL")
    clock = FakeClock(et(*DAY, 10).replace(microsecond=123456))
    fake = FakeMongo()
    args = (tmp_path / "db", fake, clock, settings(order, 3))
    prices = {"AAPL": 100 + sign * 4.5, "MSFT": 100 + sign * 3.5, "NVDA": 100 + sign * 3.5}
    async with durable(*args, sql_log=True) as engine:
        await poll_group(engine, clock, dict.fromkeys(order, 100), 1)
        await poll_group(engine, clock, {**prices, "GOOGL": 100}, 4)
        apple, group = await bus_events(engine, "alert")
        assert apple.payload["tickers"] == ["AAPL"]
        assert apple.ts == group.ts and apple.ts.microsecond == 123456
        assert set(group.payload["members"]) == {"MSFT", "NVDA"}
        assert await engine.store.flush()
        if lose_apple:
            # Rehydrate just the individual push from the full-precision event
            # log. Rounding both rows can hide the faulty comparison.
            del fake.db()["alerts"].docs[apple.payload["id"]]

    async with durable(*args, sql_log=True) as engine:
        if lose_apple:
            assert engine.gates.alerts[apple.payload["id"]].created_at == apple.ts
        stored = engine.gates.alerts[group.payload["id"]]
        assert stored.created_at.microsecond == 123000
        await poll_group(engine, clock, {**prices, "GOOGL": 100 + sign * 3.5}, 4)
        [update] = await bus_events(engine, "alert_updated")
        assert update.payload["id"] == stored.id
        assert set(stored.members) == set(order)
        assert set(update.payload["members"]) == {"MSFT", "NVDA", "GOOGL"}


def deliveries(events):
    assert len({e.payload["id"] for e in events}) == len(events)
    return [delivery(e.type, e.ts.isoformat(), e.payload) for e in events]


async def differential(record, compare):
    results = {}
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for site, fault in product(STARTUP, FAULTS):
            key = f"startup-{site}-{fault}"
            results[key] = deliveries(await startup(root / key, site, fault))
        for backend, fault, stage in product(("mongo", "durable"), YIELD_FAULTS, WRITES):
            key = f"yield-{backend}-{fault}-{stage}"
            results[key] = deliveries(await yielding_poll(root / key, backend, fault, stage))
        for fault in FAULTS:
            results[f"direct-{fault}"] = deliveries(await direct_reject(fault))
        for operation, sign, trigger, order in product(
            ("add_alert", "update_alert"), (-1, 1), (3, 4), (ORDER, ("NVDA", "MSFT", "AAPL"))
        ):
            key = f"group-{operation}-{sign}-{trigger}-{order[0]}"
            results[key] = deliveries(
                await apple_group(root / key, operation, sign, trigger, order)
            )
        for failed in (False, True):
            key = "failed-save" if failed else "O-60(a)"
            events, sources = await repeated_url(root / key, failed=failed)
            results[key] = [deliveries(events), sources]
    if record:
        record.write_text(json.dumps(results))
        return
    baseline = json.loads(compare.read_text())
    # Sole delivery exception: remembering this exact future URL prevents
    # Reuters from confirming Bloomberg. A failed save requires exact parity.
    assert baseline["O-60(a)"] == baseline["failed-save"]
    ([event], sources) = baseline["O-60(a)"]
    assert sources == 2 and event[:2] == ["alert", et(*DAY, 12, 59, 57).isoformat()]
    assert event[2]["tickers"] == ["NVDA"] and event[2]["corroboration"] == "confirmed"
    assert event[2]["kind"] == "critical_news"
    baseline["O-60(a)"] = [[], 1]
    assert baseline.keys() == results.keys()
    for key, expected in baseline.items():
        assert results[key] == expected, (key, expected, results[key])
    print(len(results) - 1, "exact matches and one verified O-60(a) suppression")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--compare", type=Path)
    args = parser.parse_args()
    asyncio.run(differential(args.record, args.compare))
