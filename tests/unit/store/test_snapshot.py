"""Snapshot: atomic last-known state, served before the first poll (P8a) [O-25, D-02]."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.store.memory import InMemoryStore
from newsengine.store.snapshot import Snapshot
from tests.fakes.market import FakeMarket, engine_settings, et, make_engine

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


async def test_atomic_write_and_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snap = Snapshot(tmp_path / "last_known.json", FakeClock(T0))
    await snap.save({"n": 1})
    assert snap.load() == {"n": 1, "saved_at": T0.isoformat()}

    def crash(src: str, dst: str) -> None:
        raise OSError("power cut between write and rename")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        await snap.save({"n": 2})
    monkeypatch.undo()
    # the half-written temp file is gone and the last good state is still there
    assert [p.name for p in tmp_path.iterdir()] == ["last_known.json"]
    assert snap.load()["n"] == 1  # type: ignore[index]

    # a stray temp file from a hard crash is never read, and is cleaned up
    stray = tmp_path / ".last_known.json.abc123"
    stray.write_text('{"format": 1, "state": {"n": 99')
    assert snap.load()["n"] == 1  # type: ignore[index]
    assert not stray.exists()

    # a corrupt main file reads as "no snapshot", never as an exception
    (tmp_path / "last_known.json").write_text("{not json")
    assert snap.load() is None
    assert Snapshot(tmp_path / "missing.json", FakeClock(T0)).load() is None


async def test_restart_serves_state_before_first_poll(tmp_path: Path) -> None:
    start = et(2026, 12, 16, 9, 40)
    clock = FakeClock(start)
    market = FakeMarket(clock)
    market.set_move("NVDA", start, -1.2)
    eng = make_engine(clock, market, state_dir=tmp_path)
    await eng.start()
    await clock.run_until(start + timedelta(minutes=5))
    await eng.stop()  # writes the snapshot
    saved = json.loads((tmp_path / "last_known.json").read_text())
    assert {v["symbol"] for v in saved["state"]["latest"]} == set(eng.symbols)

    # restart 20 minutes later with an empty store and no network: the API answers at once
    clock2 = FakeClock(start + timedelta(minutes=25))
    market2 = FakeMarket(clock2)
    market2.down = True
    eng2 = make_engine(clock2, market2, store=InMemoryStore(), state_dir=tmp_path)
    await eng2.start(run_children=False)  # before any poll
    app = create_app(engine_settings(), engine=eng2)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        r = await client.get("/state")
    assert r.status_code == 200
    rows = {row["symbol"]: row for row in r.json()}
    assert set(rows) == set(eng.symbols)
    nvda = rows["NVDA"]
    assert nvda["price"] == pytest.approx(180 * (1 - 0.012))
    assert nvda["stale"] is True and nvda["freshness"] in ("stale", "dead")
    assert nvda["age_s"] >= 20 * 60
    assert nvda["ref_price"] == pytest.approx(180.0) and nvda["ref_source"] == "alpaca"
    assert market2.calls == {}  # nothing was fetched to answer
    await eng2.stop()
