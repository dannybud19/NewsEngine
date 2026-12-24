"""Store selection, engine wiring and ``db init`` (BUILD_PLAN P9b) [D-11, D-23, O-25]."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from newsengine import cli
from newsengine.clock import FakeClock
from newsengine.config import Settings
from newsengine.engine.storage import StorageConfigError, build_store, store_backend
from newsengine.localdb import LocalDB
from newsengine.store.durable import DurableStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, engine_settings, et, make_engine

URI = "mongodb://localhost:27017/?directConnection=true"


def settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("backend", "uri", "want"),
    [
        ("auto", None, "memory"),
        ("auto", URI, "mongo"),
        ("memory", URI, "memory"),
        ("mongo", URI, "mongo"),
    ],
)
def test_store_backend_choice(clean_env: Path, backend: str, uri: str | None, want: str) -> None:
    kw: dict[str, Any] = {"storage": {"backend": backend}}
    if uri:
        kw["mongodb_uri"] = uri
    assert store_backend(settings(**kw)) == want


def test_mongo_without_uri_refuses(clean_env: Path) -> None:
    with pytest.raises(StorageConfigError, match="MONGODB_URI"):
        store_backend(settings(storage={"backend": "mongo"}))


def test_build_store_puts_mongo_behind_the_outbox(clean_env: Path) -> None:
    db = LocalDB(":memory:")
    clock = FakeClock(et(2026, 12, 16, 9, 0))
    mem = build_store(settings(), clock, db)
    assert isinstance(mem, InMemoryStore)
    s = settings(mongodb_uri=URI, storage={"db": "ne_test", "hot_window_h": 48})
    durable = build_store(s, clock, db, client_factory=FakeMongo())
    assert isinstance(durable, DurableStore) and isinstance(durable.remote, MongoStore)
    assert durable.remote.db_name == "ne_test"
    assert durable.hot_window == timedelta(hours=48)
    assert durable.tickers == list(s.symbols)
    db.close()


async def test_engine_runs_outbox_and_retention_children() -> None:
    clock = FakeClock(et(2026, 12, 16, 9, 40))
    fake = FakeMongo()
    db = LocalDB(":memory:")
    store = DurableStore(
        MongoStore("mongodb://fake", "newsengine", client_factory=fake),
        InMemoryStore(),
        db,
        clock,
    )
    eng = make_engine(clock, FakeMarket(clock), store=store)
    await eng.start()
    await clock.run_until(et(2026, 12, 16, 9, 50))
    children = set(eng.supervisor.status())
    assert {"outbox", "retention"} <= children
    health = await eng.health()
    assert health["store"]["mode"] == "mongo" and health["store"]["outbox_depth"] >= 0
    fake.down = True
    await clock.run_until(et(2026, 12, 16, 10, 5))
    health = await eng.health()
    assert health["store"]["mode"] == "mongo_degraded" and health["degraded"] is True
    fake.down = False
    await clock.run_until(et(2026, 12, 16, 10, 10))
    assert (await eng.health())["store"]["mode"] == "mongo"
    assert len(fake.db()["retention_runs"].docs) >= 1  # retention ran at start, drained
    await eng.stop()


async def test_engine_without_mongo_has_no_outbox_child() -> None:
    clock = FakeClock(et(2026, 12, 16, 9, 40))
    eng = make_engine(clock, FakeMarket(clock), cfg=engine_settings(retention={"enabled": False}))
    await eng.start()
    await clock.run_until(et(2026, 12, 16, 9, 42))
    children = set(eng.supervisor.status())
    assert "outbox" not in children and "retention" not in children
    assert (await eng.health())["store"] == {"mode": "memory", "ok": True, "outbox_depth": 0}
    await eng.stop()


async def test_db_init_creates_everything_and_prints_index(
    clean_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeMongo(prepared=False)
    s = settings(mongodb_uri=URI)
    assert await cli.db_init(s, client_factory=fake) == 0
    out = capsys.readouterr().out
    assert "create price_ticks" in out and "index alerts.dedupe_key_unique" in out
    assert '"numDimensions": 384' in out and "missing or building" in out
    assert URI not in out  # never print the connection string
    assert await cli.db_init(s, vector_index=True, client_factory=fake) == 0
    out = capsys.readouterr().out
    assert "create price_ticks" not in out  # idempotent: nothing created twice
    assert "articles_embedding: ready" in out


async def test_db_init_without_uri_or_server(
    clean_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.db_init(settings()) == 2
    fake = FakeMongo()
    fake.down = True
    assert await cli.db_init(settings(mongodb_uri=URI), client_factory=fake) == 1
    assert "cannot reach MongoDB" in capsys.readouterr().err


def test_db_init_cli_parses(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def fake_init(s: Settings, *, vector_index: bool = False, **_: Any) -> int:
        seen.append(vector_index)
        return 0

    monkeypatch.setattr(cli, "db_init", fake_init)
    assert cli.main(["db", "init"]) == 0
    assert cli.main(["init-db", "--vector-index"]) == 0
    assert seen == [False, True]


def test_check_config_reports_store(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["check-config"]) == 0
    assert json.loads(capsys.readouterr().out)["store"] == "memory"
    monkeypatch.setenv("MONGODB_URI", URI)
    assert cli.main(["check-config"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["store"] == "mongo" and URI not in out


def test_demo_never_uses_mongo(clean_env: Path) -> None:
    demo = cli.demo_settings(settings(mongodb_uri=URI), "/tmp/x")
    assert store_backend(demo) == "memory"


async def test_engine_start_survives_unauthorized_mongo() -> None:
    """Review 1: start-up with a user that may not list indexes (code 13) runs degraded."""
    clock = FakeClock(et(2026, 12, 16, 9, 40))
    fake = FakeMongo()
    fake.server.deny = {"index_information": (13, "not authorized")}
    db = LocalDB(":memory:")
    store = DurableStore(
        MongoStore("mongodb://fake", "newsengine", client_factory=fake), InMemoryStore(), db, clock
    )
    eng = make_engine(clock, FakeMarket(clock), store=store)
    await eng.start()  # never raises
    await clock.run_until(et(2026, 12, 16, 9, 45))
    assert (await eng.health())["store"]["mode"] == "mongo_degraded"
    kinds = [e.payload.get("kind") for e in await eng.bus.since(0) or [] if e.type == "status"]
    assert "store_degraded" in kinds
    fake.server.deny = {}
    await clock.run_until(et(2026, 12, 16, 9, 50))
    assert (await eng.health())["store"]["mode"] == "mongo"
    await eng.stop()


@pytest.mark.parametrize("release", [True, False])
async def test_snapshot_served_while_mongo_hangs(tmp_path: Path, release: bool) -> None:
    import asyncio

    import httpx
    from asgi_lifespan import LifespanManager

    from newsengine.api.app import create_app

    clock = FakeClock(et(2026, 12, 16, 9, 40))
    first = make_engine(clock, FakeMarket(clock), state_dir=tmp_path)
    await first.start()
    await clock.run_until(et(2026, 12, 16, 9, 42))
    price = first.book.state("NVDA").price
    assert price is not None
    await first.stop()
    entered, ready = asyncio.Event(), asyncio.Event()

    class HangingMongo(InMemoryStore):
        async def init(self) -> None:
            entered.set()
            await ready.wait()

    db = LocalDB(":memory:")
    store = DurableStore(HangingMongo(), InMemoryStore(), db, clock)
    eng = make_engine(clock, FakeMarket(clock), store=store, state_dir=tmp_path)
    app = create_app(eng.settings, engine=eng, manage_engine=True)
    async with LifespanManager(app, startup_timeout=1, shutdown_timeout=1):
        await asyncio.wait_for(entered.wait(), 1)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as c:
            rows = (await c.get("/state")).json()
            assert next(r["price"] for r in rows if r["symbol"] == "NVDA") == price
            assert (await c.get("/healthz")).status_code == 200
            assert not (await c.get("/health")).json()["store"]["ok"]
            assert eng.supervisor.status()["outbox"]["running"]
            assert "prices" not in eng.supervisor.status()
            if release:
                ready.set()
                await clock.run_until(et(2026, 12, 16, 9, 43))
                assert "prices" in eng.supervisor.status()
                assert (await c.get("/health")).json()["store"]["ok"]
    assert not eng.supervisor.started
    db.close()
