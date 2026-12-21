"""Mongo trouble at start, restarts inside the outage, and recovery (D-02, O-41, O-51).

Review round 3 of PR #25: seed query failures must not reset the startup budget, a held
first move must survive any number of restarts, and an alert made without Mongo history
must never take the id of an alert Mongo already holds.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pymongo.errors import ExecutionTimeout, NetworkTimeout, OperationFailure

from newsengine.bus.log import MemoryEventLog, SqliteEventLog
from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.models import Alert
from newsengine.scoring.gates import UNRECONCILED_ARM_BASE
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.conftest import REPO_ROOT
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, make_engine
from tests.unit.store.test_durable import NOW, alert, durable, remote_on

MIN = timedelta(minutes=1)


class Box:
    """One machine laid out like serve mode: a state directory holding the snapshot and
    ONE ``local.sqlite3`` shared by the outbox, the event log and the engine's own records.
    """

    TYPES = ("alert", "alert_deferred", "alert_updated")

    def __init__(self, tmp_path: Path, fake: FakeMongo, clock: FakeClock, market: FakeMarket):
        self.state, self.fake, self.clock, self.market = tmp_path / "state", fake, clock, market
        self.sqlite = self.state / "local.sqlite3"
        self.pushes: list[Any] = []
        self.seen = 0  # events of earlier runs that the SQLite event log gave back
        self.eng: Any = None
        self.db: LocalDB | None = None
        self.store: Any = None

    async def start(self) -> Any:
        self.state.mkdir(parents=True, exist_ok=True)
        self.db = LocalDB(self.sqlite)
        self.store, _ = durable(self.fake, self.db, self.clock)
        self.eng = make_engine(
            self.clock,
            self.market,
            store=self.store,
            state_dir=self.state,
            localdb=self.db,
            event_log=SqliteEventLog(self.db),
        )
        self.seen = len(await bus_events(self.eng, *self.TYPES))
        await self.eng.start()
        return self.eng

    async def _new(self) -> list[Any]:
        return (await bus_events(self.eng, *self.TYPES))[self.seen :]

    async def stop(self, *, crash: bool = False) -> None:
        self.pushes += await self._new()
        await self.eng.stop()
        assert self.db is not None
        self.db.close()
        if crash:  # nothing written since the last periodic snapshot survives; drop it all
            (self.state / SNAPSHOT_FILE).unlink(missing_ok=True)

    def lose_sqlite(self) -> None:
        """The shared file and its sidecars vanish, as a wiped or replaced disk would."""
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{self.sqlite}{suffix}").unlink(missing_ok=True)

    def lose_snapshot(self) -> None:
        (self.state / SNAPSHOT_FILE).unlink(missing_ok=True)

    async def events(self) -> list[Any]:
        return self.pushes + await self._new()


async def mongo_with_nvda_alert(clock: FakeClock, market: FakeMarket) -> tuple[FakeMongo, Alert]:
    """A healthy run alerts on NVDA +4.5%, then the machine's local state is lost."""
    fake = FakeMongo()
    db = LocalDB()
    store, _ = durable(fake, db, clock)
    eng = make_engine(clock, market, store=store)
    await eng.start()
    await clock.run_until(clock.now() + 5 * MIN)
    [original] = await bus_events(eng, "alert")
    await eng.stop()
    db.close()
    [prior] = await remote_on(fake).alerts()
    assert prior.id == original.payload["id"] and prior.arm == 0
    return fake, prior


def nvda_market(clock: FakeClock) -> FakeMarket:
    market = FakeMarket(clock)
    market.set_move("NVDA", NOW, 4.5)
    return market


# ------------------------------------------------------------------ blocking 1: budget
def _raise(exc: Exception) -> Any:
    def on_call(op: str, collection: str) -> None:
        if collection == "price_bars" and op == "find":
            raise exc

    return on_call


@pytest.mark.parametrize(
    "error",
    [
        ExecutionTimeout("operation exceeded time limit", 50),
        OperationFailure("not authorized on newsengine to execute command", 13),
        NetworkTimeout("timed out"),
        RuntimeError("unexpected driver failure"),
    ],
    ids=["execution_timeout", "unauthorized", "network_timeout", "unexpected"],
)
async def test_failed_close_seed_cannot_reset_startup_budget(
    tmp_path: Path, error: Exception
) -> None:
    clock = FakeClock(NOW)
    fake = FakeMongo()
    db = LocalDB()
    store, _ = durable(fake, db, clock)
    fake.server.on_call = _raise(error)
    market = FakeMarket(clock)
    market.set_move("NVDA", NOW + 3 * MIN, 4.5)
    eng = make_engine(clock, market, store=store, state_dir=tmp_path)
    await eng.start()
    try:
        await clock.run_until(NOW + timedelta(seconds=62))
        assert eng.running and market.requests
        status = eng.supervisor.status()
        assert status["outbox"]["restarts"] == 0 and status["prices"]["running"]
        await clock.run_until(NOW + 10 * MIN)
        assert eng.supervisor.status()["outbox"]["restarts"] == 0
        assert eng.last_price_poll > NOW + 9 * MIN
        [push] = await bus_events(eng, "alert")
        assert push.payload["tickers"] == ["NVDA"]
    finally:
        await eng.stop()
        db.close()


async def test_outbox_restart_before_running_keeps_the_first_deadline(tmp_path: Path) -> None:
    """Whatever kills the drainer during startup, its restarts share the first budget."""
    clock = FakeClock(NOW)
    fake = FakeMongo()
    fake.down = True
    db = LocalDB()
    store, _ = durable(fake, db, clock)
    market = FakeMarket(clock)
    eng = make_engine(clock, market, store=store, state_dir=tmp_path)
    resume, crashes = eng._resume, 0

    async def crashing(*args: Any, **kwargs: Any) -> None:
        nonlocal crashes
        if crashes < 3:
            crashes += 1
            raise RuntimeError("startup step crashed")
        await resume(*args, **kwargs)

    eng._resume = crashing
    waits: list[datetime] = []
    wait = store.wait_until_warm

    async def spy(deadline: datetime) -> None:
        waits.append(deadline)
        await wait(deadline)

    store.wait_until_warm = spy  # type: ignore[method-assign]
    await eng.start()
    try:
        await clock.run_until(NOW + 5 * MIN)
        assert crashes == 3 and eng.running and market.requests
        assert set(waits) == {NOW + timedelta(seconds=store.init_timeout_s)}
    finally:
        await eng.stop()
        db.close()


# ------------------------------------------------------------------ blocking 2: restarts
@pytest.mark.parametrize("crash", [False, True])
async def test_held_first_move_survives_restarts_during_outage(tmp_path: Path, crash: bool) -> None:
    clock = FakeClock(NOW)
    fake, prior = await mongo_with_nvda_alert(clock, nvda_market(clock))
    fake.down = True
    box = Box(tmp_path, fake, clock, nvda_market(clock))
    for _ in range(3):  # the first start and two restarts, all inside the outage
        eng = await box.start()
        await clock.run_until(clock.now() + 4 * MIN)
        assert eng.running and eng.last_price_poll is not None
        assert eng.book.state("NVDA").move_day == pytest.approx(4.5)
        assert (await eng.health())["held_moves"] == {"NVDA": 4}
        assert await box.events() == []
        await box.stop(crash=crash)
    eng = await box.start()
    try:
        await clock.run_until(clock.now() + 4 * MIN)
        assert await box.events() == [] and not await box.store.ping()
        fake.down = False
        await clock.run_until(clock.now() + 4 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == 0
        assert await box.events() == []
        assert (await eng.health())["held_moves"] == {}
        [saved] = await remote_on(fake).alerts()
        assert saved == prior
        assert eng.gates.ladders["NVDA"].arm == 0
    finally:
        await box.stop()


async def test_hold_is_dropped_when_restart_finds_mongo(tmp_path: Path) -> None:
    """A saved hold must not outlive the outage when Mongo's rows can decide: the row is
    there, so the hold is answered, nothing is pushed and nothing stays saved."""
    clock = FakeClock(NOW)
    fake, prior = await mongo_with_nvda_alert(clock, nvda_market(clock))
    fake.down = True
    box = Box(tmp_path, fake, clock, nvda_market(clock))
    await box.start()
    await clock.run_until(clock.now() + 4 * MIN)
    assert await box.events() == []
    await box.stop(crash=True)
    fake.down = False
    eng = await box.start()
    try:
        await clock.run_until(clock.now() + 4 * MIN)
        assert await box.events() == []
        assert await remote_on(fake).alerts() == [prior]
        assert (await eng.health())["held_moves"] == {}
        assert eng.localdb.kv_get("engine:initial_moves") == ""
    finally:
        await box.stop()


async def test_hold_without_a_mongo_row_waits_for_a_live_reset(tmp_path: Path) -> None:
    """O-77 as extended in round 6. Until then this case expected a push once a restart
    found Mongo with no row. The engine cannot tell a really new move from one whose
    alert was pushed by a run whose files are gone and never reached Mongo, so the hold
    stays, saved and visible, until a live reset; the next crossing then alerts."""
    clock = FakeClock(NOW)
    fake = FakeMongo()  # no earlier row
    fake.down = True
    market = nvda_market(clock)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    await clock.run_until(clock.now() + 4 * MIN)
    assert await box.events() == []
    await box.stop(crash=True)
    fake.down = False
    eng = await box.start()
    try:
        await clock.run_until(clock.now() + 4 * MIN)
        assert await box.events() == []
        assert (await eng.health())["held_moves"] == {"NVDA": 4}
        assert "NVDA" in eng.localdb.kv_get("engine:initial_moves")
        market.set_move("NVDA", clock.now(), 0.0)
        await clock.run_until(clock.now() + 2 * MIN)
        assert (await eng.health())["held_moves"] == {}
        assert eng.localdb.kv_get("engine:initial_moves") == ""
        market.set_move("NVDA", clock.now(), 4.6)
        await clock.run_until(clock.now() + 5 * MIN)
        [push] = await box.events()
        assert push.payload["tickers"] == ["NVDA"]
        assert [a.id for a in await remote_on(fake).alerts()] == [push.payload["id"]]
    finally:
        await box.stop()


# ------------------------------------------------------------------ blocking 3: new ids
@pytest.mark.parametrize("restart", ["none", "after_reset", "after_crossing"])
@pytest.mark.parametrize("crash", [False, True])
async def test_fresh_crossing_after_reset_gets_its_own_alert_row(
    tmp_path: Path, restart: str, crash: bool
) -> None:
    clock = FakeClock(NOW)
    fake, prior = await mongo_with_nvda_alert(clock, nvda_market(clock))
    fake.down = True
    start = clock.now()
    market = nvda_market(clock)
    market.set_move("NVDA", start + 5 * MIN, 0.0)
    market.set_move("NVDA", start + 10 * MIN, 4.6)
    box = Box(tmp_path, fake, clock, market)
    await box.start()
    await clock.run_until(start + 8 * MIN)
    assert await box.events() == [] and (await box.eng.health())["held_moves"] == {}
    if restart == "after_reset":
        await box.stop(crash=crash)
        await box.start()
    await clock.run_until(start + 14 * MIN)
    [push] = await box.events()
    assert push.payload["tickers"] == ["NVDA"]
    assert push.payload["id"] != prior.id
    assert push.payload["arm"] >= UNRECONCILED_ARM_BASE
    if restart == "after_crossing":
        await box.stop(crash=crash)
        await box.start()
        await clock.run_until(clock.now() + 3 * MIN)
    try:
        assert await box.events() == [push]
        fake.down = False
        await clock.run_until(clock.now() + 4 * MIN)
        assert await box.store.ping() and box.store.outbox_depth() == box.store.dead == 0
        assert await box.events() == [push]
        rows = {a.id: a for a in await remote_on(fake).alerts()}
        assert set(rows) == {prior.id, push.payload["id"]}
        assert rows[prior.id] == prior  # the earlier row is untouched
        assert rows[push.payload["id"]].created_at > prior.created_at
        # one more reset and crossing after recovery is again a new row
        again = clock.now()
        box.market.set_move("NVDA", again + MIN, 0.0)
        box.market.set_move("NVDA", again + 4 * MIN, 4.7)
        await clock.run_until(again + 8 * MIN)
        # (the hourly cap may send it to the digest: any alert event type counts)
        ids = [e.payload["id"] for e in await box.events()]
        assert len(ids) == len(set(ids)) == 2
        assert len(await remote_on(fake).alerts()) == 3
    finally:
        await box.stop()


async def test_unused_raised_arm_does_not_leak_into_the_arm_record() -> None:
    clock = FakeClock(NOW)
    eng = make_engine(clock, FakeMarket(clock))
    gates = eng.gates
    gates.raise_arm("NVDA", UNRECONCILED_ARM_BASE + 5, NOW)
    assert "NVDA" not in (gates.arm_record(NOW).cursor or "")
    gates.drop_unused_floors(keep={"NVDA"})
    assert gates.ladders["NVDA"].arm == UNRECONCILED_ARM_BASE + 5
    gates.drop_unused_floors()
    assert gates.ladders["NVDA"].arm == 0
    await eng.providers.aclose()
    eng.localdb.close()


# ------------------------------------------------------------------ alert cache backfill
async def test_alert_cache_is_filled_from_the_event_log_on_an_older_database() -> None:
    clock = FakeClock(NOW + 2 * MIN)
    log = MemoryEventLog()
    row = alert(1)
    first = make_engine(clock, FakeMarket(clock), event_log=log)
    await first.start(run_children=False)
    await first.bus.publish("alert", row.model_dump(mode="json"))
    await first.stop()
    fake = FakeMongo()
    fake.down = True
    db = LocalDB()
    store, _ = durable(fake, db, clock)
    assert db.fetch_sync("SELECT id FROM recent_alerts") == []
    eng = make_engine(clock, FakeMarket(clock), store=store, event_log=log)
    await eng.start()
    try:
        assert db.fetch_sync("SELECT id FROM recent_alerts") == [(row.id,)]
        assert store.outbox_depth() == 0
    finally:
        await eng.stop()
        db.close()


# ------------------------------------------------------------------ recordings isolation
@pytest.mark.parametrize("configured", ["data/recordings", None])
async def test_engine_built_from_repo_root_config_cannot_prune_recordings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str | None
) -> None:
    """The repository layout with its real config.toml, copied under tmp_path: old
    recordings next to that config.toml must survive an engine made by ``make_engine``."""
    from tests.fakes.market import engine_settings

    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(REPO_ROOT / "config.toml", repo / "config.toml")
    monkeypatch.chdir(repo)
    cfg = engine_settings()
    assert cfg.app.recordings_dir == "data/recordings"
    assert "recordings_dir" in cfg.app.model_fields_set  # what skipped the old redirect
    if configured is None:
        cfg = None
    files = []
    for day in ("2025-03-01", "2026-06-01", "2026-11-20", "2026-12-18"):
        folder = repo / "data" / "recordings" / day
        folder.mkdir(parents=True)
        for name in ("finnhub.jsonl.gz", "summaries.jsonl"):
            (folder / name).write_bytes(b"owner recording")
            files.append(folder / name)
    clock = FakeClock(datetime(2026, 12, 17, 15, tzinfo=UTC))
    eng = make_engine(clock, FakeMarket(clock), cfg=cfg, state_dir=tmp_path / "state")
    assert eng.prune_recordings
    used = Path(eng.settings.app.recordings_dir)
    assert used.is_absolute() and used.is_relative_to(tmp_path / "state")
    old = used / "2025-03-01"
    old.mkdir(parents=True)
    (old / "finnhub.jsonl.gz").write_bytes(b"test recording")
    await eng.start()
    await clock.run_until(clock.now() + MIN)
    await eng.stop()
    assert not old.exists()  # retention really ran, on the redirected directory
    assert all(p.read_bytes() == b"owner recording" for p in files)


def test_guard_knows_the_repository_recordings(tmp_path: Path) -> None:
    """The conftest safety net refuses every recordings root inside the checkout."""
    from tests.conftest import inside_repo_data

    assert inside_repo_data(REPO_ROOT / "data" / "recordings")
    assert inside_repo_data(Path("data/recordings"), cwd=REPO_ROOT)
    assert inside_repo_data(REPO_ROOT / "state")
    assert not inside_repo_data(tmp_path / "recordings")
    assert not inside_repo_data(Path("data/recordings"), cwd=tmp_path)
