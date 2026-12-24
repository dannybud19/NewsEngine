"""Gate history after interrupted inserts and delivery during auxiliary I/O."""

import argparse
import asyncio
import json
import sqlite3
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import timedelta
from functools import wraps
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer, get_ident
from unittest.mock import patch

import pytest
from pymongo.errors import ConnectionFailure

from newsengine.bus.log import SqliteEventLog
from newsengine.clock import FakeClock, ScaledClock
from newsengine.localdb import LocalDB
from newsengine.models import AlertKind, Direction
from newsengine.store.durable import DurableStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, et, make_engine
from tests.unit.engine.test_delivery_faults import deliveries, first_poll
from tests.unit.engine.test_group_parity import DAY, poll_group
from tests.unit.engine.test_publication import settings
from tests.unit.engine.test_retention import alert, story
from tests.unit.engine.test_storage_parity import primary

START = et(*DAY, 12, 59, 57)
REJECTS = "poller:future_rejects"


@asynccontextmanager
async def running(path, fake, clock, backend, order, trigger=4):
    db = LocalDB(path)
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
    store = remote if backend == "mongo" else DurableStore(remote, InMemoryStore(), db, clock)
    engine = make_engine(
        clock,
        FakeMarket(clock),
        store=store,
        cfg=settings(order, trigger),
        event_log=SqliteEventLog(db),
    )
    try:
        await engine.start(run_children=False)
        yield engine
    finally:
        await engine.stop()
        db.close()


async def interrupt(engine, operation, fault):
    store = engine.store
    if isinstance(store, DurableStore):
        target, name = store.hot, "add_alert"
    else:
        target, name = store._coll("alerts"), "insert_one"
    entered = asyncio.Event()

    async def pause(*args, **kwargs):
        entered.set()
        if fault == "fail":
            raise ConnectionFailure("unaccepted insert")
        await asyncio.Event().wait()

    with patch.object(target, name, pause):
        poll = asyncio.create_task(operation)
        await asyncio.wait_for(entered.wait(), timeout=2)
        if fault == "cancel":
            poll.cancel()
        with pytest.raises(asyncio.CancelledError if fault == "cancel" else ConnectionFailure):
            await poll
    assert not await store.alerts()


@pytest.mark.parametrize("backend", ["mongo", "durable"])
@pytest.mark.parametrize("fault", ["fail", "cancel"])
@pytest.mark.parametrize("critical", [False, True])
async def test_missing_insert_keeps_update_and_sequence(tmp_path, backend, fault, critical):
    clock = FakeClock(et(*DAY, 10))
    order = ("MSFT", "NVDA", "AAPL") if critical else ("AAPL",)
    args = (tmp_path / "db", FakeMongo(), clock, backend, order)
    flat = dict.fromkeys(order, 100)
    async with running(*args) as engine:
        await poll_group(engine, clock, flat, 1)
        if critical:
            await interrupt(engine, first_poll(engine, clock), fault)
            await poll_group(engine, clock, flat, 3)
        else:
            price = {"AAPL": 104.5}
            await poll_group(engine, clock, price, 2)
            await interrupt(engine, poll_group(engine, clock, price, 1), fault)
            clock.advance(60)
            for outlet, verb in (("reuters", "to acquire"), ("bloomberg", "agrees to buy")):
                title = f"Oracle {verb} Apple for $400 billion"
                provider = primary(outlet, clock.now(), [(outlet, title, 0)])
                [item] = await provider.get_news()
                item = item.model_copy(update={"tickers": ("AAPL",)})
                await engine.on_news(await engine.news_poller.ingest([item]))
                clock.advance(1)
        events = await bus_events(engine, "alert", "alert_deferred", "alert_updated")
        # O-97: the second newsroom confirms the story, one more update of the same alert
        event, *confirmed = events
        assert (event.type, event.payload["tickers"]) == (
            "alert_updated",
            ["NVDA" if critical else "AAPL"],
        )
        assert [(e.type, e.payload["id"]) for e in confirmed] == (
            [] if critical else [("alert_updated", event.payload["id"])]
        )
        if not critical:
            assert event.ts == et(*DAY, 10, 4)
        row = engine.gates.alerts[event.payload["id"]]
        assert row.seq == event.seq
        assert engine.gates.interrupts == [row.created_at]
        assert not await engine.store.alerts()
    async with running(*args) as engine:
        await poll_group(engine, clock, flat, 2)
        [restored] = await engine.store.alerts()
        assert restored.id == row.id and restored.seq == event.seq
        assert not await bus_events(engine, "alert", "alert_deferred")


async def test_locked_recovery_schema_allows_first_poll_and_shutdown(tmp_path):
    path = tmp_path / "db"
    lock = sqlite3.connect(str(path) + ".recovery", check_same_thread=False)
    lock.execute("PRAGMA journal_mode=WAL")
    lock.execute("BEGIN IMMEDIATE")
    release = Timer(4, lock.rollback)
    release.start()
    clock = ScaledClock(START)
    try:
        async with running(path, FakeMongo(), clock, "durable", ("NVDA",)) as engine:
            [event] = await first_poll(engine, clock)
        assert event.type == "alert" and event.ts.replace(microsecond=0) == START
        assert clock.mono() < 3
    finally:
        release.cancel()
        release.join()
        lock.close()


@pytest.mark.parametrize("fault", ["fail", "slow"])
async def test_direct_lookup_cannot_lose_or_delay_live_news(tmp_path, fault):
    clock = ScaledClock(START)
    fake = FakeMongo()
    collection = MongoStore("mongodb://fake", "newsengine", client_factory=fake)._coll(
        "ingest_state"
    )
    find = collection.find_one

    async def intercept(query, *args, **kwargs):
        if query.get("_id") == REJECTS:
            if fault == "fail":
                raise ConnectionFailure("reject lookup")
            await asyncio.sleep(5)
        return await find(query, *args, **kwargs)

    with patch.object(collection, "find_one", intercept):
        async with running(tmp_path / "db", fake, clock, "mongo", ("NVDA",)) as engine:
            [event] = await first_poll(engine, clock)
        assert event.type == "alert" and event.ts.replace(microsecond=0) == START
        assert clock.mono() < 3


# Use the connection boundary, including schema and close, so adding a new
# statement cannot silently bypass the fault inventory.
SCHEMA_SITES = ("quota", "bus_events", "outbox", "outbox_dead", "kv")
SQL_SITES = (
    "mkdir",
    "open",
    "wal",
    "sync",
    *SCHEMA_SITES,
    "close",
    "cursor read",
    "group scan",
    "key scan",
    "pending read",
    "queue read",
    "insert",
    "ack",
    "key read",
    "key write",
    "group read",
    "group write",
    "cursor write",
    "key delete",
    "group delete",
)
MONGO_SITES = ("history", "lookup", "replace", "fallback", "replay", "due", "alerted", "compact")


def statement(sql, params, pending):
    if sql.startswith("PRAGMA"):
        return "wal" if "journal_mode" in sql else "sync"
    if sql.startswith("CREATE TABLE IF NOT EXISTS"):
        return sql.split()[5]
    if "outbox" in sql:
        if sql.startswith("SELECT"):
            return "pending read" if pending else "queue read"
        return "insert" if sql.startswith("INSERT") else "ack"
    key = params[0]
    kind = "cursor" if key == REJECTS else "group" if key.startswith("alertgroup:") else "key"
    if sql.startswith("SELECT"):
        return kind + (" scan" if "LIKE" in sql else " read")
    return kind + (" delete" if sql.startswith("DELETE") else " write")


class Probe:
    def __init__(self, site, fault):
        self.loop = asyncio.get_running_loop()
        self.caller = asyncio.current_task()
        self.thread = get_ident()
        self.entered = asyncio.Event()
        self.site = site
        self.fault = fault
        self.seen = []
        self.violations = []
        self.closed = asyncio.Event()

    def hit(self, name):
        first = name not in self.seen
        self.seen.append(name)
        if name not in SQL_SITES + MONGO_SITES:
            self.violations.append(name)
        if first and name == self.site:
            self.loop.call_soon_threadsafe(self.entered.set)
            return True
        return False

    def sqlite(self, name):
        if get_ident() == self.thread:
            self.violations.append(name)
        if self.hit(name):
            if self.fault == "slow":
                time.sleep(5)
            else:
                raise sqlite3.OperationalError(name)

    async def mongo(self, name):
        if asyncio.current_task() is self.caller:
            self.violations.append(name)
        if self.hit(name):
            if self.fault == "slow":
                await asyncio.sleep(5)
            else:
                raise ConnectionFailure(name)

    def guard(self, method):
        # A worker thread alone is insufficient if its caller joins it.
        @wraps(method)
        async def checked(obj, *args, **kwargs):
            primary = (
                isinstance(obj, LocalDB)
                and method.__name__ in ("fetch", "execute")
                and obj._worker is None
            )
            if method.__name__ == "get_ingest_state":
                primary = args[0] != REJECTS
            elif method.__name__ == "set_ingest_state":
                primary = args[0].key != REJECTS
            if not primary and asyncio.current_task() is self.caller:
                self.violations.append(method.__qualname__)
            return await method(obj, *args, **kwargs)

        return checked

    @contextmanager
    def intercept(self, path, fake):
        probe = self
        connect = sqlite3.connect
        mkdir = Path.mkdir

        class Connection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                probe.sqlite(statement(sql, parameters, "pending read" not in probe.seen))
                return super().execute(sql, parameters)

            def close(self):
                try:
                    probe.sqlite("close")
                finally:
                    super().close()
                    probe.loop.call_soon_threadsafe(probe.closed.set)

        def open_db(filename, **kwargs):
            if str(filename) == str(path) + ".recovery":
                self.sqlite("open")
                kwargs["factory"] = Connection
            return connect(filename, **kwargs)

        def directory(parent, *args, **kwargs):
            if parent == path.parent and get_ident() != self.thread:
                self.sqlite("mkdir")
            return mkdir(parent, *args, **kwargs)

        ingest = fake.db()["ingest_state"]
        get = ingest.find_one
        put = ingest.replace_one
        alerts = fake.db()["alerts"]
        stories = fake.db()["stories"]
        update = stories.update_many

        async def lookup(query, *args, **kwargs):
            if query.get("_id") == REJECTS:
                await self.mongo("fallback" if self.site == "fallback" else "lookup")
            return await get(query, *args, **kwargs)

        async def replace(query, *args, **kwargs):
            if query.get("_id") == REJECTS:
                await self.mongo("replace" if self.site == "replace" else "replay")
            return await put(query, *args, **kwargs)

        def watched(find):
            def read(query=None, *args, **kwargs):
                cursor = find(query, *args, **kwargs)
                if query and ("story_id" in query or query.get("tier") == 2):
                    if "story_id" in query:
                        name = "history" if "created_at" in query else "alerted"
                    else:
                        name = "due"
                    to_list = cursor.to_list

                    async def load(length):
                        await self.mongo(name)
                        return await to_list(length)

                    cursor.to_list = load
                return cursor

            return read

        async def compact(query, *args, **kwargs):
            if "_id" in query:
                await self.mongo("compact")
            return await update(query, *args, **kwargs)

        with (
            patch.object(sqlite3, "connect", open_db),
            patch.object(Path, "mkdir", directory),
            patch.object(ingest, "find_one", lookup),
            patch.object(ingest, "replace_one", replace),
            patch.object(alerts, "find", watched(alerts.find)),
            patch.object(stories, "find", watched(stories.find)),
            patch.object(stories, "update_many", compact),
            ExitStack() as guards,
        ):
            if hasattr(DurableStore, "wait_for_recovery"):
                cursor_methods = (
                    "get_ingest_state",
                    "set_ingest_state",
                    "_save_rejects",
                    "_write_rejects",
                    "_wait_for_rejects",
                )
                for cls, names in (
                    (LocalDB, ("open_recovery", "read_cache", "save_cache", "fetch", "execute")),
                    (MongoStore, ("alerts_for_stories", "_load_rejects", *cursor_methods)),
                    (
                        DurableStore,
                        (
                            "_load_recovery",
                            "_load_history",
                            "_retire_old_alert_keys",
                            "wait_for_recovery",
                            *cursor_methods,
                            "_save_copies",
                            "_finish_maintenance",
                            "_maintain",
                            "_prune_groups",
                            "_prune_alert_keys",
                            "_cached",
                            "_remember",
                            "_forget",
                            "_drain_rejects",
                            "_ack_reject",
                            "_enqueue_reject",
                        ),
                    ),
                ):
                    for name in names:
                        guards.enter_context(
                            patch.object(cls, name, self.guard(getattr(cls, name)))
                        )
            yield


async def background_run(path, site, fault, existing):
    """One timed lifecycle without fixture waits for recovery or an explicit drain."""
    clock = FakeClock(START)
    fake = FakeMongo()
    backend = "mongo" if site in ("lookup", "replace") else "durable"
    seed = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
    old = START - timedelta(days=1)
    await seed.upsert_story(story(7, old).model_copy(update={"tier": 2}))
    await seed.add_alert(
        alert(8, old).model_copy(
            update={
                "kind": AlertKind.MARKET_WIDE,
                "members": ["MSFT", "AAPL"],
                "direction": Direction.UP,
                "window_start": old,
            }
        )
    )
    if existing:
        db = LocalDB(str(path) + ".recovery")
        db.kv_set("alertkey:expired", "[]")
        db.kv_set("alertgroup:expired", "{}")
        db.close()
    probe = Probe(site, fault)
    current = hasattr(DurableStore, "wait_for_recovery")
    before = time.monotonic()
    with probe.intercept(path, fake), ExitStack() as stack:
        if site == "fallback":
            stack.enter_context(patch.object(MongoStore, "all_ingest_states", None))
        async with running(path, fake, clock, backend, ("NVDA", "AAPL")) as engine:
            store = engine.store
            first = primary("first", START, [("cnbc", "Nvidia earnings", 5)])
            assert not await engine.news_poller.ingest(await first.get_news())
            if backend == "durable":
                if current:
                    await store.compact("stories", 2, 3, START, [], non_alerted_fields=["summary"])
                engine.supervisor.add("outbox", store.run)
                await engine.supervisor.start()
            if current and site != "close":
                await asyncio.wait_for(probe.entered.wait(), timeout=2)
            await first_poll(engine, clock)
            # Also run the price path and poll news again during the same stall.
            await poll_group(engine, clock, {"AAPL": 104.5}, 3)
            engine.news_poller._due.clear()
            await first_poll(engine, clock)
            events = await bus_events(engine, "alert", "alert_deferred")
        elapsed = time.monotonic() - before
        assert elapsed < 3, (site, elapsed)
        if current and site == "close":
            await asyncio.wait_for(probe.entered.wait(), timeout=2)
        if current and backend == "durable" and (fault == "slow" or site not in ("mkdir", "open")):
            # Only the harness waits for the worker to release the temporary file.
            await asyncio.wait_for(probe.closed.wait(), timeout=7)
        assert not probe.violations, probe.violations
        if current:
            assert site in probe.seen, (site, probe.seen)
        assert events[0].type == "alert" and events[0].ts == START
        return deliveries(events)


@pytest.mark.parametrize("site", SQL_SITES + MONGO_SITES)
async def test_optional_storage_failure_cannot_block_lifecycle(tmp_path, site):
    await background_run(tmp_path / "db", site, "fail", True)


async def test_retention_uses_one_t3_row_and_defers_extra_reads_at_shutdown(tmp_path):
    from tests.unit.engine.test_retention import job

    path = tmp_path / "db"
    clock = FakeClock(START)
    fake = FakeMongo()
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
    old = START - timedelta(days=93)
    await remote.upsert_story(story(2, old).model_copy(update={"tier": 2}))
    async with running(path, fake, clock, "durable", ("NVDA",)) as engine:
        await job(engine.store, clock).run(START)
        queued = engine.store.localdb.fetch_sync(
            "SELECT doc FROM outbox WHERE op='compact' AND collection='stories'"
        )
        assert sum(json.loads(row[0])["to_tier"] == 3 for row in queued) == 1
        [push] = await first_poll(engine, clock)
        calls = len(fake.server.calls)
    assert not any(
        op == "find" and name in ("alerts", "stories") for op, name, _ in fake.server.calls[calls:]
    )
    assert [row.id for row in await remote.alerts()] == [push.payload["id"]]
    async with running(path, fake, clock, "durable", ("NVDA",)) as engine:
        assert await engine.store.flush()
        stored = await remote.get_story("s2")
        assert stored.tier == 3 and stored.summary is None


async def test_final_drain_cannot_spawn_status_after_bus_shutdown(tmp_path):
    fake = FakeMongo()
    async with running(tmp_path / "db", fake, FakeClock(START), "durable", ("NVDA",)) as engine:
        [push] = await first_poll(engine, engine.clock)
        engine.store._degrade(ConnectionFailure("retention timeout"))
        await asyncio.gather(*engine._bg)
    # The final successful drain recovers Mongo after Engine.stop joined its bus tasks.
    assert not engine._bg
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
    assert [row.id for row in await remote.alerts()] == [push.payload["id"]]


async def differential(record, compare):
    baseline = json.loads(compare.read_text()) if compare else {}
    results = {}
    with TemporaryDirectory() as root:
        for existing in (False, True):
            sites = list(SQL_SITES + MONGO_SITES)
            if not existing:
                sites.remove("key delete")
                sites.remove("group delete")
            for site, fault in product(sites, ("fail", "slow")):
                key = f"{site}-{existing}-{fault}"
                path = Path(root) / key
                results[key] = await background_run(path, site, fault, existing)
                if compare:
                    assert results[key] == baseline[key], (key, results[key], baseline[key])
    if record:
        record.write_text(json.dumps(results))
    else:
        assert results == baseline
        print(len(results), "exact background storage matches")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--compare", type=Path)
    args = parser.parse_args()
    asyncio.run(differential(args.record, args.compare))
