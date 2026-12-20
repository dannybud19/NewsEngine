"""Compare real delivery times and single SQLite failures across an engine restart."""

import argparse
import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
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
async def durable(path, fake, clock, cfg):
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
    engine = make_engine(clock, FakeMarket(clock), store=store, cfg=cfg)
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


@pytest.mark.parametrize("close,price", [(110, 105), (90, 94.5)])
async def test_reference_reversal_survives_event_log_recovery(close, price):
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
    fallback = make_engine(clock, FakeMarket(clock), cfg=cfg, store=engine.store, event_log=log)
    await fallback.start(run_children=False)
    with patch.object(fallback, "_write", wraps=fallback._write) as write:
        await poll_group(fallback, clock, {"AAPL": price}, 8)
        # The gates already persisted this observation.
        write.assert_not_awaited()
    assert not await bus_events(fallback, "alert")
    [update] = await bus_events(fallback, "alert_updated")
    assert update.payload["id"] == first.payload["id"]
    assert update.payload["direction"] != first.payload["direction"]
    assert update.payload["ref_price"] == 100 and update.payload["move_pct"] == price - 100
    await fallback.stop()

    restored = make_engine(clock, FakeMarket(clock), cfg=cfg, event_log=log)
    await restored.start(run_children=False)
    [row] = await restored.store.alerts()
    assert row.id == first.payload["id"] and row.ref_price == 100
    assert row.move_pct == price - 100 and row.direction.value == first.payload["direction"]
    assert (4, first.payload["direction"], 0) in restored.gates.ladders["AAPL"].fired
    await restored.stop()


async def differential(record, compare):
    results = {}
    for sign in (-1, 1):
        for trigger in (3, 4):
            results[f"summary-{sign}-{trigger}"] = await publication_times(trigger, sign)
        with TemporaryDirectory() as directory:
            path = Path(directory)
            writes, normal = await fault_run(path / "normal", sign)
            results[f"normal-{sign}"] = normal
            # H1-6 also writes local caches. Match outbox operations by
            # ordinal and content, and fail every additional write in pytest.
            outbox = 0
            for index, write in enumerate(writes, 1):
                if len(write) == 3:
                    outbox += 1
                    _, events = await fault_run(path / str(index), sign, index)
                    results[f"fault-{sign}-{outbox}-{write}"] = events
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
