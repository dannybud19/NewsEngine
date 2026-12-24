"""Replay single SQLite faults on the full news, price and restart paths."""

import argparse
import asyncio
import json
import sqlite3
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from newsengine.clock import FakeClock
from newsengine.models import NewsItem
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import bus_events, et
from tests.fakes.prices import quote
from tests.unit.cluster.helpers import make_article
from tests.unit.engine.test_group_parity import DAY, poll_group
from tests.unit.engine.test_publication import durable, settings


def primary(name, now, headlines):
    items = [
        NewsItem(
            provider="massive_news",
            url=f"https://{outlet}.com/story",
            headline=title,
            published_at=now + timedelta(hours=hours),
            first_seen_at=now,
            tickers=("NVDA",),
        )
        for outlet, title, hours in headlines
    ]
    return SimpleNamespace(name=name, capabilities=True, get_news=AsyncMock(return_value=items))


@pytest.mark.usefixtures("stuck_thread")
@pytest.mark.parametrize("start", [et(*DAY, 10), et(*DAY, 12, 59, 56)])
@pytest.mark.parametrize("shutdown", [False, True])
async def test_second_primary_during_rejected_url_write(tmp_path, start, shutdown):
    clock = FakeClock(start)
    cfg = settings(("NVDA",), 4)
    async with durable(tmp_path / "db", FakeMongo(), clock, cfg, sql_log=True) as engine:
        engine._catchup = None
        engine.book.update(quote(100, start, pc=100, pc_date=start.date() - timedelta(days=1)))
        first = primary("first", start, [("cnbc", "Nvidia reports earnings", 5)])
        second = primary(
            "second",
            start,
            [
                ("reuters", "Microsoft to buy Nvidia", 0),
                ("bloomberg", "Microsoft agrees to buy Nvidia", 0),
            ],
        )
        poller = engine.news_poller
        poller.primaries = [first, second]
        poller.media_chain.providers = []
        due = start + timedelta(seconds=2)
        poller._due[second.name] = due
        entered = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()

        def stall():
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(10) or shutdown:
                raise sqlite3.OperationalError("reject failed")

        recovery = getattr(engine.store, "recovery", None)
        if recovery:
            recovery._conn.create_function("stall", 0, stall)
            recovery.execute_sync(
                "CREATE TEMP TRIGGER slow_reject BEFORE INSERT ON outbox "
                "WHEN new.op='set_ingest_state' BEGIN SELECT stall(); END"
            )
        # SQLite appends happen on a real worker thread. Wait for delivery before
        # advancing simulated time past the critical-news window.
        delivered = asyncio.Event()
        on_news = engine.on_news

        async def observe(articles, now):
            await on_news(articles, now)
            if articles:
                delivered.set()

        engine.on_news = observe
        engine.supervisor.add("news", engine._news_loop)
        await engine.supervisor.start()
        worker = engine.supervisor.task("news")
        try:
            if recovery:
                await asyncio.wait_for(entered.wait(), timeout=5)
            await clock.settle()
            if shutdown:
                stopping = asyncio.create_task(engine.stop())
                await clock.settle()
                release.set()
                await asyncio.wait_for(asyncio.shield(stopping), timeout=2)
                await clock.run_until(start + timedelta(seconds=8))
                assert worker.cancelled()
                second.get_news.assert_not_awaited()
                assert not await bus_events(engine, "alert", "alert_deferred")
            else:
                await clock.run_until(due)
                second.get_news.assert_awaited_once()
                await asyncio.wait_for(delivered.wait(), timeout=2)
                await clock.run_until(start + timedelta(seconds=5))
                release.set()
                await engine.supervisor.stop()
                [event] = await bus_events(engine, "alert", "alert_deferred")
                assert (event.type, event.ts, event.payload["kind"]) == (
                    "alert",
                    due,
                    "critical_news",
                )
                assert event.payload["tickers"] == ["NVDA"]
                assert event.payload["corroboration"] == "confirmed"
            first.get_news.assert_awaited_once()
        finally:
            release.set()
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)


async def test_slow_reject_writer_keeps_latest_poll_through_shutdown(tmp_path):
    from newsengine.store.ingest import FUTURE_REJECTS_KEY, parse_rejects

    clock = FakeClock(et(*DAY, 10))
    fake = FakeMongo()
    args = (tmp_path / "db", fake, clock, settings())
    async with durable(*args) as engine:
        store = engine.store
        started = asyncio.Event()
        resume = asyncio.Event()
        execute = store.recovery.execute
        inserts = []

        async def pause(sql, params):
            if "INSERT INTO outbox" in sql:
                inserts.append(params)
                started.set()
                await resume.wait()
            return await execute(sql, params)

        with patch.object(store.recovery, "execute", pause):
            try:
                for i in range(6):
                    provider = primary("first", clock.now(), [(f"outlet{i}", "Nvidia results", 5)])
                    await engine.news_poller.ingest(await provider.get_news())
                    await asyncio.wait_for(started.wait(), timeout=2)
                    assert store.outbox_depth() > 0
                    clock.advance(2)
            finally:
                resume.set()
            await engine.stop()
            await store._wait_for_rejects()
            assert len(inserts) == 2
    fake.server.down = True
    async with durable(*args) as engine:
        state = await engine.store.get_ingest_state(FUTURE_REJECTS_KEY)
        assert len(parse_rejects(state.cursor)) == 6


async def price_poll(engine, clock, prices):
    try:
        await poll_group(engine, clock, prices, 1)
    except sqlite3.OperationalError:
        clock.advance(60)


async def takeover(engine, clock, ticker):
    name = {"AAPL": "Apple", "MSFT": "Microsoft"}[ticker]
    for outlet, verb in (("reuters", "to acquire"), ("bloomberg", "agrees to buy")):
        title = f"Oracle {verb} {name} for $400 billion"
        article = make_article(title, ticker, clock.now(), outlet=outlet)
        try:
            await engine.on_news([article])
        except sqlite3.OperationalError:
            continue


async def flush(store):
    try:
        await store.flush()
    except sqlite3.OperationalError:
        # A one-shot failure during the drain is spent. Complete it before restart.
        assert await store.flush()


async def schedule(path, case, sign, inject=nullcontext, reverse_order=False):
    clock = FakeClock(et(*DAY, 10))
    fake = FakeMongo()
    order = ("NVDA", "AAPL", "MSFT") if case == "cap" else ("AAPL", "NVDA", "MSFT")
    cfg = settings(order[::-1] if reverse_order else order, 4 if case == "cap" else 3)
    flat = dict.fromkeys(order, 100)
    move = dict.fromkeys(order, 100 + sign * 3.5)
    reverse = dict.fromkeys(order, 100 - sign * 4.5)
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        with inject(engine.store.localdb):
            await price_poll(engine, clock, flat)
            if case == "cap":
                for _ in range(5):
                    await price_poll(engine, clock, {**flat, "NVDA": 100 - sign * 5.5})
                await price_poll(engine, clock, flat)
            else:
                await price_poll(engine, clock, {"AAPL": 100, "NVDA": 100})
                for _ in range(3):
                    await price_poll(engine, clock, move)
                if case == "attach":
                    await takeover(engine, clock, "MSFT")
                await price_poll(engine, clock, move)
            await flush(engine.store)
    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        with inject(engine.store.localdb):
            if case == "cap":
                for ticker, pct in (("AAPL", 4.5), ("MSFT", -4.5)):
                    for _ in range(4):
                        await price_poll(engine, clock, {**flat, ticker: 100 + sign * pct})
            else:
                if case == "reversal":
                    await price_poll(engine, clock, flat)
                    await takeover(engine, clock, "AAPL")
                    for _ in range(3):
                        await price_poll(engine, clock, flat)
                else:
                    engine.book.update(
                        quote(
                            move["MSFT"],
                            clock.now(),
                            ticker="MSFT",
                            pc=100,
                            observed=clock.now() - timedelta(minutes=15),
                            pc_date=clock.now().date() - timedelta(days=1),
                        )
                    )
                    await price_poll(engine, clock, {"AAPL": move["AAPL"]})
                    await price_poll(engine, clock, move)
                    for _ in range(2):
                        await price_poll(engine, clock, {**move, "AAPL": 100 + sign * 7.5})
                for _ in range(3):
                    await price_poll(engine, clock, reverse)
            await flush(engine.store)
        return await bus_events(engine, "alert")


def fail_once(db, operation, kind, nth, matches):
    execute = db.execute_sync

    def inject(sql, params=()):
        if "INTO outbox" in sql and params[1] == operation:
            row = json.loads(params[2])
            if row["kind"] == kind and (operation == "add_alert" or row["seq"] is not None):
                matches.append(row)
                if len(matches) == nth:
                    raise sqlite3.OperationalError("single outbox fault")
        return execute(sql, params)

    return patch.object(db, "execute_sync", inject)


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("case", ["cap", "attach", "reversal"])
async def test_single_fault_preserves_later_slots(tmp_path, case, sign):
    matches = []
    target = {
        "cap": ("add_alert", "price_only", 1),
        "reversal": ("add_alert", "critical_news", 1),
        "attach": ("update_alert", "market_wide", 3),
    }[case]

    def inject(db):
        return fail_once(db, *target, matches)

    events = await schedule(tmp_path / "db", case, sign, inject)
    if case == "cap":
        assert matches[0]["tickers"] == ["NVDA"]
        assert [(e.ts, e.payload["tickers"]) for e in events] == [
            (et(*DAY, 10, 9), ["AAPL"]),
            (et(*DAY, 10, 13), ["MSFT"]),
        ]
    elif case == "reversal":
        assert matches[0]["tickers"] == ["AAPL"]
        assert [(e.ts, e.payload["kind"]) for e in events] == [(et(*DAY, 10, 4), "market_wide")]
    else:
        assert matches[2]["seq"] and matches[2]["gate_trace"][-1] == "member joined MSFT"
        assert [(e.ts, e.payload["kind"]) for e in events] == [
            (et(*DAY, 10, 4), "market_wide"),
            # O-85: the takeover the group held is pushed when it is confirmed, not only with
            # the 4% step of the same stock at 10:11
            (et(*DAY, 10, 5), "critical_news"),
        ]
        assert events[-1].payload["tickers"] == ["MSFT"]


@pytest.mark.parametrize("sign", [-1, 1])
async def test_failed_apple_insert_still_counts_against_reversal_group(tmp_path, sign):
    """Seed 518 reconstruction. Let Apple's price expire so neither side retries its push."""
    clock = FakeClock(et(*DAY, 10))
    peers = ("NVDA", "MSFT", "GOOGL")
    cfg = settings((*peers, "AAPL"), 3)
    flat = dict.fromkeys(cfg.symbols, 100)
    args = (tmp_path / "db", FakeMongo(), clock, cfg)
    async with durable(*args, sql_log=True) as engine:
        await poll_group(engine, clock, flat, 1)
        await poll_group(engine, clock, {**flat, **dict.fromkeys(peers, 100 + sign * 3.5)}, 4)
    async with durable(*args, sql_log=True) as engine:
        await poll_group(engine, clock, flat, 1)
        matches = []
        with fail_once(engine.store.localdb, "add_alert", "critical_news", 1, matches):
            await takeover(engine, clock, "AAPL")
        assert [row["tickers"] for row in matches] == [["AAPL"]]
        clock.advance(600)
        await poll_group(engine, clock, dict.fromkeys(peers, 100 - sign * 3.5), 5)
        first, reversal = await bus_events(engine, "alert", "alert_deferred")
        assert (first.type, first.ts) == ("alert", et(*DAY, 10, 3))
        assert (reversal.type, reversal.ts) == ("alert_deferred", et(*DAY, 10, 18))
        assert first.payload["kind"] == reversal.payload["kind"] == "market_wide"
        assert set(first.payload["tickers"]) == set(reversal.payload["tickers"]) == set(peers)
        assert "budget:spent (2/h, 2/day)" in reversal.payload["gate_trace"]


RECOVERY_SITES = ("insert", "delete", "cursor", "key", "group", "expire")


async def recovery_run(path, site, fault):
    """Hold each new SQLite write open while another ticker crosses its rung."""
    clock = FakeClock(et(*DAY, 10))
    cfg = settings(("MSFT", "NVDA", "GOOGL", "AAPL"), 4)
    async with durable(path, FakeMongo(), clock, cfg, sql_log=True) as engine:
        prices = dict.fromkeys(cfg.symbols, 104.5)
        prices["AAPL"] = 100
        await poll_group(engine, clock, prices, 4)
        prices["AAPL"] = 95.5
        await poll_group(engine, clock, prices, 2)
        store = engine.store
        if not hasattr(store, "recovery"):
            await poll_group(engine, clock, prices, 1)
        else:
            from newsengine.models import IngestState
            from newsengine.store.ingest import FUTURE_REJECTS_KEY, dump_rejects

            state = IngestState(key=FUTURE_REJECTS_KEY, cursor=dump_rejects({"url": clock.now()}))
            if site in ("delete", "cursor"):
                await store.set_ingest_state(state)
            entered = asyncio.Event()
            release = Event()
            loop = asyncio.get_running_loop()
            execute = store.recovery.execute_sync

            def stall(sql, params=()):
                if "outbox" in sql:
                    target = "insert" if "INSERT" in sql else "delete"
                elif "DELETE" in sql:
                    target = "expire"
                elif params[0] == FUTURE_REJECTS_KEY:
                    target = "cursor"
                else:
                    target = "group" if params[0].startswith("alertgroup:") else "key"
                if target == site and not release.is_set():
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(5)
                    if fault != "slow":
                        raise sqlite3.OperationalError("failed recovery write")
                return execute(sql, params)

            with patch.object(store.recovery, "execute_sync", stall):
                if site == "insert":
                    op = store.set_ingest_state(state)
                elif site == "expire":
                    op = store._forget("alertkey:expired")
                else:
                    op = store.drain()
                task = asyncio.create_task(op)
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    await asyncio.wait_for(poll_group(engine, clock, prices, 1), timeout=2)
                    assert not task.done()
                    if fault == "cancel":
                        task.cancel()
                finally:
                    release.set()
                if fault == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif fault == "fail" and site == "insert":
                    with pytest.raises(sqlite3.OperationalError):
                        await task
                else:
                    await task
            assert await store.flush()
        await poll_group(engine, clock, prices, 3)
        return await bus_events(engine, "alert")


@pytest.mark.parametrize("site", RECOVERY_SITES)
@pytest.mark.parametrize("fault", ["slow", "fail", "cancel"])
async def test_each_recovery_write_during_publication(tmp_path, site, fault):
    events = await recovery_run(tmp_path / "db", site, fault)
    assert [(e.ts, e.payload["kind"]) for e in events] == [
        (et(*DAY, 10, 2), "market_wide"),
        (et(*DAY, 10, 6), "price_only"),
    ]
    assert events[-1].payload["tickers"] == ["AAPL"]


def delivery(channel, timestamp, payload):
    fields = (
        "id",
        "created_at",
        "kind",
        "tickers",
        "tier",
        "priority",
        "direction",
        "ladder_level",
        "move_pct",
        "reason",
        "corroboration",
        "url",
        "sources",
        "hourly_cap_exempt",
        "deferred",
    )
    return [channel, timestamp, {field: payload[field] for field in fields}]


async def statement_run(path, case, sign, reverse_order, fail_at=None, *, recovery=False):
    """Intercept the connection itself, including startup, reads and cleanup."""
    statements = []
    connect = sqlite3.connect
    target = f"{path}.recovery" if recovery else str(path)

    class Connection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            signature = [sql]
            if "INTO outbox " in sql:
                doc = json.loads(parameters[2])
                signature.extend([parameters[1], doc.get("kind"), doc.get("seq")])
            if "INTO bus_events " in sql:
                signature.extend([parameters[1], json.loads(parameters[3]).get("kind")])
            statements.append(signature)
            if len(statements) == fail_at:
                raise sqlite3.OperationalError("single SQLite fault")
            return super().execute(sql, parameters)

    def open_db(filename, **kwargs):
        if str(filename) == target:
            kwargs["factory"] = Connection
        return connect(filename, **kwargs)

    with patch.object(sqlite3, "connect", open_db):
        try:
            await schedule(path, case, sign, reverse_order=reverse_order)
        except sqlite3.OperationalError as exc:
            assert str(exc) == "single SQLite fault"
    # Read the durable stream independently even if startup or teardown failed.
    db = connect(path)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bus_events'").fetchone():
            return statements, []
        rows = db.execute(
            "SELECT type, ts, payload FROM bus_events WHERE type IN ('alert','alert_deferred') "
            "ORDER BY seq"
        )
        events = [delivery(channel, ts, json.loads(payload)) for channel, ts, payload in rows]
        ids = [payload["id"] for _, _, payload in events]
        assert len(set(ids)) == len(ids)
        return statements, events
    finally:
        db.close()


async def test_single_recovery_read_failure_cannot_abort_startup(tmp_path):
    args = ("cap", 1, False)
    statements, normal = await statement_run(tmp_path / "normal", *args, recovery=True)
    assert [(channel, row["tickers"]) for channel, _, row in normal] == [
        ("alert", ["NVDA"]),
        ("alert", ["AAPL"]),
        ("alert_deferred", ["MSFT"]),
    ]
    reads = [i for i, (sql, *_) in enumerate(statements, 1) if sql.startswith("SELECT")]
    # Both launches read alert keys, the cursor, pending rejects and groups.
    assert len(reads) >= 8
    for index in reads:
        attempted, events = await statement_run(tmp_path / str(index), *args, index, recovery=True)
        assert attempted[:index] == statements[:index]
        assert events == normal, (index, statements[index - 1])


async def differential(record, compare):
    baseline = json.loads(compare.read_text()) if compare else {}
    results = {}
    total = 0
    auxiliary = 0
    for case in ("attach", "reversal", "cap"):
        for sign in (-1, 1):
            for reverse in (False, True):
                key = f"{case}-{sign}-{reverse}"
                with TemporaryDirectory() as directory:
                    path = Path(directory)
                    args = (case, sign, reverse)
                    statements, normal = await statement_run(path / "normal", *args)
                    results[key] = [statements, normal]
                    if compare:
                        assert results[key] == baseline[key][:2], key
                        # Main has no sibling file. Every failure here must produce
                        # its ordinary deliveries, including on a cold start.
                        extra, events = await statement_run(path / "cache", *args, recovery=True)
                        assert extra and events == normal
                        for index in range(1, len(extra) + 1):
                            attempted, events = await statement_run(
                                path / f"cache-{index}", *args, index, recovery=True
                            )
                            assert attempted[:index] == extra[:index], (key, index)
                            assert events == normal, (key, index, extra[index - 1], events, normal)
                            auxiliary += 1
                    for index in range(1, len(statements) + 1):
                        attempted, events = await statement_run(path / str(index), *args, index)
                        assert attempted[:index] == statements[:index], (key, index)
                        if compare:
                            assert events == baseline[key][index + 1], (
                                key,
                                index,
                                statements[index - 1],
                                events,
                                baseline[key][index + 1],
                            )
                        results[key].append(events)
                        total += 1
                print(key, len(statements), "statements")
    for site in RECOVERY_SITES:
        for fault in ("slow", "fail", "cancel"):
            with TemporaryDirectory() as directory:
                pushes = await recovery_run(Path(directory) / "db", site, fault)
                results[f"{site}-{fault}"] = [
                    delivery(e.type, e.ts.isoformat(), e.payload) for e in pushes
                ]
    if record:
        record.write_text(json.dumps(results))
    else:
        assert results == baseline
        print(auxiliary, "additional single-statement faults on the recovery file")
    print(total, "single-statement faults and", len(RECOVERY_SITES) * 3, "recovery cases")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--compare", type=Path)
    args = parser.parse_args()
    asyncio.run(differential(args.record, args.compare))
