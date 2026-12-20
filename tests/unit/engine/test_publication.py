"""Compare real delivery times and single SQLite failures across an engine restart."""

import argparse
import asyncio
import json
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import get_ident
from unittest.mock import patch

import pytest

from newsengine.bus.log import SqliteEventLog
from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.models import NewsItem
from newsengine.store.durable import DurableStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from newsengine.summarise import FakeSummariser
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, engine_settings, et, make_engine
from tests.unit.engine.test_group_parity import CEO, DAY, PRODUCT, poll_group, send_news

ORDER = ("MSFT", "NVDA", "AAPL")


def settings(order=ORDER, trigger=3, breakthrough=None):
    cfg = engine_settings(
        price={"trigger_pct": trigger}, alerts={"quiet_breakthrough_pct": breakthrough}
    )
    by_symbol = {ticker.symbol: ticker for ticker in cfg.tickers}
    cfg.tickers = [by_symbol[ticker] for ticker in order]
    return cfg


@asynccontextmanager
async def durable(path, fake, clock, cfg, *, sql_log=False):
    # Each process starts without a snapshot or a daily bar.
    db = LocalDB(path)
    store = DurableStore(
        MongoStore("mongodb://fake", "newsengine", client_factory=fake),
        InMemoryStore(),
        db,
        clock,
        hot_window_h=24,
        tickers=cfg.symbols,
    )
    log = SqliteEventLog(db) if sql_log else None
    engine = make_engine(clock, FakeMarket(clock), store=store, cfg=cfg, event_log=log)
    await engine.start(run_children=False)
    try:
        yield engine
    finally:
        await engine.stop()
        db.close()


async def publication_times(trigger, sign):
    clock = FakeClock(et(*DAY, 10, 0))
    summary = FakeSummariser(clock=clock, delay_s=5)
    engine = make_engine(
        clock, FakeMarket(clock), cfg=settings(trigger=trigger), summariser=summary
    )
    await engine.start(run_children=False)
    prices = dict.fromkeys(ORDER, 100)
    await poll_group(engine, clock, prices, 1)
    prices["MSFT"] = prices["NVDA"] = 100 + sign * (trigger + 0.5)
    await poll_group(engine, clock, prices, 1)
    prices["AAPL"] = 100 + sign * 5.5
    await poll_group(engine, clock, prices, 1)
    await send_news(engine, clock, "AAPL", CEO)
    task = asyncio.create_task(poll_group(engine, clock, prices, 1))
    await clock.settle()
    clock.advance(5)
    await task
    assert summary.calls == 1
    events = await bus_events(engine, "alert", "alert_deferred")
    group, apple = events
    assert "AAPL" in group.payload["tickers"]
    assert apple.payload["tickers"] == ["AAPL"]
    assert apple.payload["direction"] == group.payload["direction"]
    await engine.stop()
    return [(event.type, event.payload["kind"], event.ts.isoformat()) for event in events]


@pytest.mark.parametrize("trigger", [3, 4])
@pytest.mark.parametrize("sign", [-1, 1])
async def test_publish_group_before_slow_summary(trigger, sign):
    group, apple = await publication_times(trigger, sign)
    at = et(*DAY, 10, 3)
    assert group == ("alert", "market_wide", at.isoformat())
    assert apple == (
        "alert" if trigger == 3 else "alert_deferred",
        "news_and_move",
        (at + timedelta(seconds=5)).isoformat(),
    )


async def fault_run(path, sign, fail_at=None):
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    prices = dict.fromkeys(ORDER, 100 + sign * 3.5)
    prices["AAPL"] = 100 + sign * 4.5
    writes = []
    async with durable(path, fake, clock, settings()) as engine:
        await poll_group(engine, clock, dict.fromkeys(ORDER, 100), 1)
        db = engine.store.localdb
        execute = db.execute_sync

        def inject(sql, params=()):
            if "INTO outbox" in sql:
                doc = json.loads(params[2])
                writes.append((params[1], doc["kind"], doc["seq"] is not None))
            else:
                writes.append((params[0].split(":")[0],))
            if len(writes) == fail_at:
                raise sqlite3.IntegrityError("single write failure")
            return execute(sql, params)

        with patch.object(db, "execute_sync", inject):
            try:
                await poll_group(engine, clock, prices, 5)
            except sqlite3.IntegrityError as exc:
                assert str(exc) == "single write failure"
        await poll_group(engine, clock, prices, 6)
        events = await bus_events(engine, "alert")
        assert await engine.store.flush()
    async with durable(path, fake, clock, settings()) as engine:
        await poll_group(engine, clock, prices, 8)
        events += await bus_events(engine, "alert")
        wake = await engine.build_digest("wake")
        assert not wake or not wake.items
    assert len({e.payload["id"] for e in events}) == len(events)
    return writes, [
        (
            e.payload["kind"],
            e.payload["tickers"],
            e.ts.isoformat(),
            e.payload["priority"],
            e.payload["ladder_level"],
        )
        for e in events
    ]


@pytest.mark.parametrize("sign", [-1, 1])
async def test_each_publication_write_can_fail_once(tmp_path, sign):
    writes, normal = await fault_run(tmp_path / "normal", sign)
    assert ("update_alert", "market_wide", True) in writes
    for index in range(1, len(writes) + 1):
        attempted, actual = await fault_run(tmp_path / str(index), sign, index)
        assert attempted[:index] == writes[:index]
        # A rejected first insert can change the group leader or put the
        # individual move back through its hold. Neither can lose a push.
        group, apple = actual
        assert group[0] == "market_wide" and set(group[1]) == set(ORDER)
        assert group[2] == normal[0][2]
        assert apple[:2] == ("price_only", ["AAPL"])
        failed_insert = next(w for w in writes[index - 1 :] if len(w) == 3) == (
            "add_alert",
            "price_only",
            False,
        )
        assert apple[2] == (et(*DAY, 10, 4).isoformat() if failed_insert else normal[1][2])
        assert apple[3:] == normal[1][3:] and group[3:] == normal[0][3:]
    group, apple = normal
    assert group[:2] == ("market_wide", ["MSFT", "AAPL", "NVDA"])
    assert apple[:2] == ("price_only", ["AAPL"])


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("single", [False, True])
async def test_no_closing_print_does_not_repeat_move(tmp_path, sign, single):
    clock = FakeClock(et(*DAY, 16, 0))
    fake = FakeMongo()
    cfg = settings(trigger=4, breakthrough=7 if single else None)
    prices = dict.fromkeys(ORDER, 100 + sign * 4.5)
    if single:
        prices = {**dict.fromkeys(ORDER, 100), "AAPL": 100 + sign * 7.5}
    async with durable(tmp_path / "db", fake, clock, cfg) as engine:
        await poll_group(engine, clock, dict.fromkeys(ORDER, 100), 1)
        await poll_group(engine, clock, prices, 8)
        [event] = await bus_events(engine, "alert", "alert_deferred")
        assert event.type == ("alert" if single else "alert_deferred")
        assert event.ts == et(*DAY, 16, 5)
        assert await engine.store.flush()
    async with durable(tmp_path / "db", fake, clock, cfg) as engine:
        await poll_group(engine, clock, prices, 8)
        assert not await bus_events(engine, "alert", "alert_deferred")
        wake = await engine.build_digest("wake")
        if single:
            assert not wake or not wake.items
        else:
            [item] = wake.items
            assert item.alert_id == event.payload["id"]


@pytest.mark.parametrize("sign", [-1, 1])
async def test_missing_close_preserves_google_takeover(tmp_path, sign):
    from tests.unit.cluster.helpers import make_article

    order = ("NVDA", "GOOGL", "MSFT")
    cfg = settings(order, 4, 4.5)
    clock = FakeClock(et(*DAY, 16, 0))
    fake = FakeMongo()
    async with durable(tmp_path / "db", fake, clock, cfg) as engine:
        await poll_group(engine, clock, dict.fromkeys(order, 100), 1)
        await poll_group(engine, clock, dict.fromkeys(order, 100 + sign * 4.5), 6)
        [group] = await bus_events(engine, "alert")
        assert group.payload["kind"] == "market_wide"
        assert await engine.store.flush()
    async with durable(tmp_path / "db", fake, clock, cfg) as engine:
        prices = dict.fromkeys(order, 100 + sign * 5.5)
        await poll_group(engine, clock, prices, 3)
        await send_news(engine, clock, "NVDA", "Nvidia plans new product line")
        await poll_group(engine, clock, prices, 2)
        await send_news(engine, clock, "GOOGL", "Oracle to acquire Google for $400 billion")
        await poll_group(engine, clock, prices, 1)
        await engine.on_news(
            [make_article("Oracle agrees to buy Google", "GOOGL", clock.now(), outlet="bloomberg")]
        )
        [story] = engine.clusterer.stories("GOOGL")
        assert story.corroboration.value == "confirmed"
        [push] = await bus_events(engine, "alert")
        assert push.payload["kind"] == "critical_news"
        assert push.payload["story_id"] == story.id
        assert push.ts == et(*DAY, 16, 13)


@pytest.mark.parametrize("delay", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("close,price", [(110, 105), (110, 104.5), (90, 95), (101, 105.5)])
async def test_missing_close_never_blocks_next_interrupt(tmp_path, close, price, restart, delay):
    clock = FakeClock(et(*DAY, 16, 0))
    fake = FakeMongo()
    cfg = settings(("AAPL", "MSFT"), trigger=4, breakthrough=7)
    path = tmp_path / "db"
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"AAPL": close, "MSFT": 100}, 1)
        await send_news(engine, clock, "AAPL", CEO)
        await poll_group(engine, clock, {"AAPL": price, "MSFT": 100}, 8)
        [first] = await bus_events(engine, "alert_deferred")
        assert first.payload["ref_price"] == close
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await send_news(engine, clock, "MSFT", "Microsoft plans new product line")
        db = engine.store.localdb
        execute = db.execute_sync

        def inject(sql, params=()):
            if "INTO bus_events" in sql and params[1] == "alert_updated":
                if delay:
                    clock.advance(5)
                else:
                    raise sqlite3.IntegrityError("event log unavailable")
            return execute(sql, params)

        with patch.object(db, "execute_sync", inject):
            await poll_group(engine, clock, {"AAPL": price, "MSFT": 107.5}, 4)
        assert not await bus_events(engine, "alert_updated")
        [apple] = [a for a in await engine.store.alerts() if a.id == first.payload["id"]]
        assert apple.ref_price == 100 and apple.move_pct == pytest.approx(price - 100)
        if not restart:
            await poll_group(engine, clock, {"AAPL": price, "MSFT": 100}, 5)
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"AAPL": price, "MSFT": 100}, 5)
        [push] = await bus_events(engine, "alert")
        assert push.payload["tickers"] == ["MSFT"] and push.payload["ladder_level"] == 7
        assert push.ts == et(*DAY, 16, 12)
        [item] = (await engine.build_digest("wake")).items
        assert item.move_pct == pytest.approx(price - 100)


@pytest.mark.parametrize("close,price", [(110, 105), (90, 94.5), (110, 104.5), (90, 95)])
async def test_reference_reversal_survives_snapshot_recovery(tmp_path, close, price):
    clock = FakeClock(et(*DAY, 16, 0))
    cfg = settings(("AAPL",), trigger=4)
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    await poll_group(engine, clock, {"AAPL": close}, 1)
    await send_news(engine, clock, "AAPL", PRODUCT)
    await poll_group(engine, clock, {"AAPL": price}, 8)
    [first] = await bus_events(engine, "alert_deferred")
    assert first.payload["ref_price"] == close and first.payload["ladder_level"] == 4
    await engine.stop()

    log = engine.event_log
    fallback = make_engine(
        clock, FakeMarket(clock), cfg=cfg, store=engine.store, event_log=log, state_dir=tmp_path
    )
    await fallback.start(run_children=False)
    with patch.object(fallback, "_write", wraps=fallback._write) as write:
        await poll_group(fallback, clock, {"AAPL": price}, 8)
        # The gates already persisted this observation.
        write.assert_not_awaited()
    assert not await bus_events(fallback, "alert")
    assert not await bus_events(fallback, "alert_updated")
    [updated] = await fallback.store.alerts()
    assert updated.id == first.payload["id"]
    assert updated.ref_price == 100 and updated.move_pct == price - 100
    assert updated.move_pct * first.payload["move_pct"] < 0
    await fallback.stop()

    # The event log alone has the original crossing. A snapshot has
    # the later observation without needing another publication.
    replay = make_engine(clock, FakeMarket(clock), cfg=cfg, event_log=log)
    await replay.start(run_children=False)
    [logged] = await replay.store.alerts()
    assert logged.id == first.payload["id"] and logged.ref_price == close
    assert logged.move_pct == first.payload["move_pct"]
    assert logged.direction.value == first.payload["direction"]
    assert (4, first.payload["direction"], 0) in replay.gates.ladders["AAPL"].fired
    await replay.stop()
    restored = make_engine(clock, FakeMarket(clock), cfg=cfg, event_log=log, state_dir=tmp_path)
    await restored.start(run_children=False)
    assert not await bus_events(restored, "alert", "alert_updated")
    [row] = await restored.store.alerts()
    assert row.id == first.payload["id"] and row.ref_price == 100
    assert row.move_pct == price - 100 and row.direction.value == first.payload["direction"]
    assert (4, first.payload["direction"], 0) in restored.gates.ladders["AAPL"].fired
    await restored.stop()


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("delay", [False, True])
@pytest.mark.parametrize("prefix", ["alertgroup:", "alertkey:market_wide", "alertkey:price_only"])
async def test_cache_cannot_interrupt_apple(tmp_path, sign, restart, delay, prefix):
    publisher = get_ident()
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    prices = dict.fromkeys(ORDER, 100 + sign * 3.5)
    prices["AAPL"] = 100 + sign * 4.5
    flat = dict.fromkeys(ORDER, 100)
    path = tmp_path / "db"
    async with durable(path, fake, clock, settings(), sql_log=True) as engine:
        await poll_group(engine, clock, flat, 1)
        db = engine.store.recovery
        execute = db.execute_sync
        attempts = []

        def inject(sql, params=()):
            if (
                "INTO kv" in sql
                and params[0].startswith(prefix)
                and not attempts
                and engine.store.localdb.fetch_sync("SELECT seq FROM bus_events WHERE type='alert'")
            ):
                attempts.append(get_ident())
                if delay:
                    clock.advance(5)
                else:
                    raise sqlite3.IntegrityError("cache unavailable")
            return execute(sql, params)

        with patch.object(db, "execute_sync", inject):
            await poll_group(engine, clock, prices, 3)
            assert await engine.store.flush()
        assert attempts and publisher not in attempts
        if not restart:
            await poll_group(engine, clock, flat, 5)
    async with durable(path, fake, clock, settings(), sql_log=True) as engine:
        await poll_group(engine, clock, flat, 5)
        group, apple = await bus_events(engine, "alert")
        assert group.payload["kind"] == "market_wide"
        assert group.payload["tickers"] == ["MSFT", "AAPL", "NVDA"]
        assert apple.payload["tickers"] == ["AAPL"] and apple.payload["ladder_level"] == 4
        assert group.ts == apple.ts == et(*DAY, 10, 3)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("delay", [False, True])
@pytest.mark.parametrize("prefix", ["alertgroup:", "alertkey:"])
async def test_cache_cleanup_cannot_abort_restart(tmp_path, restart, delay, prefix):
    publisher = get_ident()
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    path = tmp_path / "db"
    flat = dict.fromkeys(ORDER, 100)
    async with durable(path, fake, clock, settings(), sql_log=True) as engine:
        await poll_group(engine, clock, flat, 1)
        await poll_group(engine, clock, {**dict.fromkeys(ORDER, 103.5), "AAPL": 104.5}, 3)
        db = engine.store.recovery
        key = prefix + "corrupt"
        db.kv_set(key, "invalid")
        execute = LocalDB.execute_sync
        attempts = []

        def inject(connection, sql, params=()):
            if "DELETE FROM kv" in sql and key in params:
                attempts.append(get_ident())
                if delay:
                    clock.advance(5)
                else:
                    raise sqlite3.IntegrityError("cache cleanup failed")
            return execute(connection, sql, params)

        if not restart:
            with patch.object(LocalDB, "execute_sync", inject):
                assert await engine.store.flush()
                await engine.store._maybe_evict()
                await poll_group(engine, clock, flat, 4)
    with patch.object(LocalDB, "execute_sync", inject):
        async with durable(path, fake, clock, settings(), sql_log=True) as engine:
            assert attempts and publisher not in attempts
            await poll_group(engine, clock, flat, 4)
            group, apple = await bus_events(engine, "alert")
            assert group.payload["kind"] == "market_wide"
            assert apple.payload["tickers"] == ["AAPL"]
            assert group.ts == apple.ts == et(*DAY, 10, 3)


@pytest.mark.parametrize("sign", [-1, 1])
async def test_two_missing_close_restarts_preserve_wake_group(tmp_path, sign):
    clock = FakeClock(et(*DAY, 16, 0))
    fake = FakeMongo()
    cfg = settings(("AAPL", "MSFT", "NVDA"), trigger=4)
    prices = dict.fromkeys(cfg.symbols, 100 + sign * 4.5)
    path = tmp_path / "db"
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, dict.fromkeys(cfg.symbols, 100), 1)
        await send_news(engine, clock, "AAPL", CEO)
        await poll_group(engine, clock, prices, 6)
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {**prices, "AAPL": 100 - sign * 5.5}, 6)
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {**prices, "AAPL": 100 + sign * 5.5}, 6)
        fired = engine.gates.ladders["AAPL"].fired
        assert fired == {(4, "up" if sign > 0 else "down", 0)}
        wake = await engine.build_digest("wake")
        assert len(wake.items) == 2
        assert any(item.headline.startswith("Market-wide") for item in wake.items)
        assert any(item.headline == CEO for item in wake.items)


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("trigger", [3, 4])
@pytest.mark.parametrize("interrupt", [False, True])
async def test_matching_crossing_before_lost_print(tmp_path, sign, trigger, interrupt):
    clock = FakeClock(et(*DAY, 16, 0))
    fake = FakeMongo()
    breakthrough = trigger + 0.5 if interrupt else None
    cfg = settings(("AAPL", "MSFT", "NVDA"), trigger, breakthrough)
    prices = dict.fromkeys(cfg.symbols, 100 + sign * (trigger + 0.5))
    prices["AAPL"] = 100 + sign * 4.5
    flat = dict.fromkeys(cfg.symbols, 100)
    path = tmp_path / "db"
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, flat, 1)
        await poll_group(engine, clock, {**flat, "AAPL": prices["AAPL"]}, 6)
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, prices, 6)
        [group] = [a for a in await engine.store.alerts() if a.members]
        assert set(group.members) == set(cfg.symbols)
        if breakthrough:
            apple, delivered = await bus_events(engine, "alert")
            assert apple.payload["tickers"] == ["AAPL"]
            assert set(delivered.payload["members"]) == {"MSFT", "NVDA"}
        else:
            wake = await engine.build_digest("wake")
            assert len(wake.items) == 2
            [item] = [i for i in wake.items if i.alert_id == group.id]
            assert "AAPL" not in item.headline and "AAPL" not in item.one_line
            assert "MSFT" in item.headline and "NVDA" in item.headline


@pytest.mark.parametrize("delay", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("table", ["kv", "outbox"])
async def test_future_reject_saved_after_news_push(tmp_path, table, delay, restart):
    from newsengine.store.ingest import FUTURE_REJECTS_KEY

    publisher = get_ident()
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    cfg = settings(("NVDA",), 4)
    path = tmp_path / "db"
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        now = clock.now()
        items = [
            NewsItem(
                provider="massive_news",
                url=f"https://{outlet}.com/story",
                headline=headline,
                published_at=now + timedelta(hours=hours),
                first_seen_at=now,
                tickers=("NVDA",),
            )
            for outlet, headline, hours in (
                ("reuters", "Microsoft to buy Nvidia", 0),
                ("bloomberg", "Microsoft agrees to buy Nvidia", 0),
                ("cnbc", "Nvidia releases earnings", 5),
            )
        ]
        db = engine.store.recovery
        execute = db.execute_sync
        attempts = []

        def inject(sql, params=()):
            if f"INTO {table}" in sql and FUTURE_REJECTS_KEY in str(params) and not attempts:
                attempts.append(get_ident())
                if delay:
                    clock.advance(5)
                else:
                    raise sqlite3.IntegrityError("reject unavailable")
            return execute(sql, params)

        engine._catchup = None
        poller = engine.news_poller
        poller.primaries = []
        with (
            patch.object(poller, "_poll_media", return_value=items),
            patch.object(engine, "_nap_until", side_effect=asyncio.CancelledError),
            patch.object(db, "execute_sync", inject),
        ):
            with pytest.raises(asyncio.CancelledError):
                await engine._news_loop()
            assert await engine.store.flush()
        assert attempts and publisher not in attempts
        [push] = await bus_events(engine, "alert")
        assert push.ts == now and push.payload["kind"] == "critical_news"
    if restart:
        async with durable(path, fake, clock, cfg, sql_log=True) as engine:
            await poll_group(engine, clock, {"NVDA": 100}, 5)
            assert await bus_events(engine, "alert") == [push]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("delay", [False, True])
async def test_reference_switch_needs_no_arm_write(tmp_path, restart, delay):
    clock = FakeClock(et(*DAY, 15, 55))
    fake = FakeMongo()
    cfg = settings(("AAPL", "MSFT"), 4, 7)
    path = tmp_path / "db"
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"AAPL": 104.5, "MSFT": 100}, 6)
        db = engine.store.localdb
        execute = db.execute_sync
        attempts = []

        def inject(sql, params=()):
            if "INTO outbox" in sql and "gates:arms" in str(params):
                attempts.append(clock.now())
                if delay:
                    clock.advance(5)
                else:
                    raise sqlite3.IntegrityError("reference rearm")
            return execute(sql, params)

        with patch.object(db, "execute_sync", inject):
            await poll_group(engine, clock, {"AAPL": 104.5, "MSFT": 107.5}, 6)
        assert not attempts
        [push] = await bus_events(engine, "alert")
        assert push.ts == et(*DAY, 16, 5) and push.payload["tickers"] == ["MSFT"]
    if restart:
        async with durable(path, fake, clock, cfg, sql_log=True) as engine:
            await poll_group(engine, clock, {"AAPL": 104.5, "MSFT": 107.5}, 6)
            assert await bus_events(engine, "alert") == [push]


async def test_shutdown_during_news_delivery_retains_rejected_url(tmp_path):
    from newsengine.store.ingest import FUTURE_REJECTS_KEY

    clock = FakeClock(et(*DAY, 10, 0))
    cfg = settings(("NVDA",), 4)
    fake = FakeMongo()
    path = tmp_path / "db"
    item = NewsItem(
        provider="massive_news",
        url="https://reuters.com/future",
        headline="Nvidia releases earnings",
        published_at=clock.now() + timedelta(hours=5),
        first_seen_at=clock.now(),
        tickers=("NVDA",),
    )
    async with durable(path, fake, clock, cfg) as engine:
        engine._catchup = None
        poller = engine.news_poller
        poller.primaries = []
        with (
            patch.object(poller, "_poll_media", return_value=[item]),
            patch.object(engine, "on_news", side_effect=asyncio.CancelledError) as delivery,
            pytest.raises(asyncio.CancelledError),
        ):
            await engine._news_loop()
        delivery.assert_awaited_once()
    fake.server.down = True
    async with durable(path, fake, clock, cfg) as engine:
        assert await engine.store.get_ingest_state(FUTURE_REJECTS_KEY)
        corrected = item.model_copy(update={"published_at": clock.now()})
        assert not await engine.news_poller.ingest([corrected])


@pytest.mark.parametrize("reject", [False, True])
async def test_flush_cannot_block_apple_inside_sqlite(tmp_path, reject):
    from newsengine.models import IngestState
    from newsengine.store.ingest import FUTURE_REJECTS_KEY, dump_rejects

    clock = FakeClock(et(*DAY, 10, 0))
    async with durable(
        tmp_path / "db", FakeMongo(), clock, settings(trigger=4), sql_log=True
    ) as engine:
        prices = dict.fromkeys(ORDER, 100)
        await poll_group(engine, clock, prices, 1)
        prices["MSFT"] = 104.5
        await poll_group(engine, clock, prices, 5)
        prices["AAPL"] = 104.5
        await poll_group(engine, clock, prices, 2)
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def stall():
            if not started.is_set():
                loop.call_soon_threadsafe(started.set)
                time.sleep(5)

        db = engine.store.recovery
        db._conn.create_function("stall", 0, stall)
        if reject:
            db.execute_sync(
                "CREATE TEMP TRIGGER slow_reject BEFORE INSERT ON outbox "
                "WHEN new.op='set_ingest_state' BEGIN SELECT stall(); END"
            )
            state = IngestState(
                key=FUTURE_REJECTS_KEY, cursor=dump_rejects({"future": clock.now()})
            )
            operation = asyncio.create_task(engine.store.set_ingest_state(state))
        else:
            db.execute_sync(
                "CREATE TEMP TRIGGER slow_key BEFORE INSERT ON kv "
                "WHEN new.k LIKE 'alertkey:%' BEGIN SELECT stall(); END"
            )
            operation = asyncio.create_task(engine.store.flush())
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            before = time.monotonic()
            await poll_group(engine, clock, prices, 1)
            events = await bus_events(engine, "alert")
            assert events[-1].payload["tickers"] == ["AAPL"]
            elapsed = time.monotonic() - before
            assert elapsed < 1
            print(f"Apple published in {elapsed:.4f}s during {operation.get_name()}")
            assert not operation.done()
        finally:
            if reject:
                await operation
            else:
                # Apple's new rows arrived while the earlier batch was copying.
                assert not await operation
                assert engine.store.outbox_depth() > 0
        assert await engine.store.flush()


async def test_failed_reject_cleanup_does_not_block_alert_outbox(tmp_path):
    from newsengine.models import IngestState
    from newsengine.store.ingest import FUTURE_REJECTS_KEY, dump_rejects

    clock = FakeClock(et(*DAY, 10, 0))
    async with durable(tmp_path / "db", FakeMongo(), clock, settings(trigger=4)) as engine:
        store = engine.store
        await store.set_ingest_state(
            IngestState(key=FUTURE_REJECTS_KEY, cursor=dump_rejects({"future": clock.now()}))
        )
        store.recovery.execute_sync(
            "CREATE TEMP TRIGGER fail_delete BEFORE DELETE ON outbox "
            "BEGIN SELECT RAISE(ABORT, 'cleanup failed'); END"
        )
        await poll_group(engine, clock, {"AAPL": 100}, 1)
        await poll_group(engine, clock, {"AAPL": 104.5}, 3)
        [push] = await bus_events(engine, "alert")
        assert not await store.flush()
        assert store.localdb.fetch_sync("SELECT op FROM outbox") == []
        assert store.outbox_depth() == 1
        store.recovery.execute_sync("DROP TRIGGER fail_delete")
        assert await store.flush()
        assert await bus_events(engine, "alert") == [push]


async def test_unavailable_recovery_file_cannot_prevent_publication(tmp_path):
    path = tmp_path / "db"
    (tmp_path / "db.recovery").mkdir()
    clock = FakeClock(et(*DAY, 10, 0))
    async with durable(path, FakeMongo(), clock, settings(trigger=4), sql_log=True) as engine:
        await poll_group(engine, clock, {"AAPL": 100}, 1)
        await poll_group(engine, clock, {"AAPL": 104.5}, 3)
        [apple] = await bus_events(engine, "alert")
        assert apple.payload["tickers"] == ["AAPL"]
        assert await engine.store.flush()


async def shared_write_run(path, sign, order, restart, flatten, fail_at=None):
    """Fail a specific statement once at the crossing, then advance to the next poll."""
    clock = FakeClock(et(*DAY, 10, 0))
    fake = FakeMongo()
    flat = dict.fromkeys(ORDER, 100)
    prices = dict.fromkeys(ORDER, 100 + sign * 3.5)
    prices["AAPL"] = 100 + sign * 4.5
    following = flat if flatten else prices
    writes = []
    async with durable(path, fake, clock, settings(order), sql_log=True) as engine:
        await poll_group(engine, clock, flat, 1)
        await poll_group(engine, clock, prices, 2)
        db = engine.store.localdb
        execute = db.execute_sync

        def inject(sql, params=()):
            if "INTO outbox" in sql:
                doc = json.loads(params[2])
                writes.append((sql, params[1], doc["kind"], doc["seq"] is not None))
            else:
                assert "INTO bus_events" in sql
                writes.append((sql, params[1], json.loads(params[3])["kind"]))
            if len(writes) == fail_at:
                raise sqlite3.IntegrityError("single crossing fault")
            return execute(sql, params)

        with patch.object(db, "execute_sync", inject):
            try:
                await poll_group(engine, clock, prices, 1)
            except sqlite3.IntegrityError as exc:
                assert str(exc) == "single crossing fault"
                clock.advance(60)
        assert clock.now() == et(*DAY, 10, 4)
        if not restart:
            await poll_group(engine, clock, following, 6)
        assert await engine.store.flush()
    async with durable(path, fake, clock, settings(order), sql_log=True) as engine:
        await poll_group(engine, clock, following, 6)
        events = await bus_events(engine, "alert")
    pushes = []
    for event in events:
        row = event.payload
        tickers = sorted(row["tickers"])
        if row["kind"] == "market_wide" and "AAPL" not in tickers:
            # Only the already-published direct crossing may be projected out.
            assert pushes and pushes[0][0:2] == ("price_only", ["AAPL"])
            assert pushes[0][4:] == (4, row["direction"])
            tickers = sorted([*tickers, "AAPL"])
        pushes.append(
            (
                row["kind"],
                tickers,
                event.ts.isoformat(),
                row["priority"],
                row["ladder_level"],
                row["direction"],
            )
        )
    # These schedules never rearm. A recovered crossing must occur only once.
    crossings = [
        (kind, tuple(tickers), level, direction) for kind, tickers, _, _, level, direction in pushes
    ]
    assert len(crossings) == len(set(crossings))
    return writes, pushes


async def shared_faults(path, results, sign, order, restart, flatten):
    case = (sign, order, restart, flatten)
    writes, normal = await shared_write_run(path / "normal", *case)
    results[f"shared-{case}"] = [writes, normal]
    for index, write in enumerate(writes, 1):
        attempts, events = await shared_write_run(path / str(index), *case, index)
        assert attempts[:index] == writes[:index]
        results[f"fault-{case}-{index}-{write}"] = events


async def differential(record, compare):
    results = {}
    for sign in (-1, 1):
        for trigger in (3, 4):
            results[f"summary-{sign}-{trigger}"] = await publication_times(trigger, sign)
        with TemporaryDirectory() as directory:
            path = Path(directory)
            writes, normal = await fault_run(path / "normal", sign)
            results[f"normal-{sign}"] = normal
            # Only main's outbox operations belong on the synchronous path.
            assert all(len(write) == 3 for write in writes)
            outbox = 0
            for index, write in enumerate(writes, 1):
                if len(write) == 3:
                    outbox += 1
                    _, events = await fault_run(path / str(index), sign, index)
                    results[f"fault-{sign}-{outbox}-{write}"] = events
        for order in (ORDER, ORDER[::-1]):
            for restart in (False, True):
                for flatten in (False, True):
                    with TemporaryDirectory() as directory:
                        await shared_faults(Path(directory), results, sign, order, restart, flatten)
    if record:
        record.write_text(json.dumps(results))
        return
    baseline = json.loads(compare.read_text())
    assert results.keys() == baseline.keys()
    for key, after in json.loads(json.dumps(results)).items():
        before = baseline[key]
        if before == after:
            continue
        # H1-6 recovers an insert or a composition failure. Require
        # every baseline push in order, with no delay or priority change.
        assert key.startswith("fault-") and ("add_alert" in key or "False" in key)
        assert len(after) == 2
        for current in after:
            if before and current[0] == before[0][0]:
                old = before.pop(0)
                assert current[:2] == old[:2] and current[3:] == old[3:]
                assert current[2] <= old[2]
        assert not before, key
    print(len(results), "publication cases")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--compare", type=Path)
    args = parser.parse_args()
    asyncio.run(differential(args.record, args.compare))
