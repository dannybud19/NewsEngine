"""Restarts without Mongo: the engine as `make run` builds it with an empty MONGODB_URI
(LocalStore, SQLite event log and snapshot in one state folder) [O-88, G2 row P5]."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.cluster.embedder import HashingEmbedder
from newsengine.engine.pipeline import Engine
from newsengine.store.local import ROWS_FILE, LocalStore
from newsengine.store.memory import InMemoryStore
from newsengine.summarise import FakeSummariser
from tests.fakes.market import FakeMarket, FakeNews, engine_settings, uk

DAY = (2026, 12, 17)
MIN = timedelta(minutes=1)


def say(market: FakeMarket, at: datetime, source: str, headline: str) -> None:
    host = {"Reuters": "reuters.com", "Bloomberg": "bloomberg.com"}.get(source, "cnbc.com")
    url = f"https://www.{host}/{at:%H%M}/{len(market.news)}"
    market.add_news(FakeNews("AAPL", at, headline, url, source))


class Laptop:
    """One state folder; the engine on it can be stopped or killed, and started again."""

    def __init__(self, tmp_path: Path, start: datetime, backend: str = "auto") -> None:
        self.state = tmp_path / "state"
        self.clock = FakeClock(start)
        self.market = FakeMarket(self.clock)
        app = {"recordings_dir": str(tmp_path / "recordings")}
        self.cfg = engine_settings(app=app, storage={"backend": backend})
        self.eng: Any = None

    async def start(self) -> None:
        self.eng = Engine.build(
            self.cfg,
            self.clock,
            transport=self.market.transport,
            summariser=FakeSummariser(clock=self.clock),
            embedder=HashingEmbedder(),
            state_dir=self.state,
            record=False,
        )
        await self.eng.start()

    async def kill(self) -> None:
        """No final snapshot, no last write: what is on disk now is all there is."""
        await self.eng.supervisor.stop()
        tasks = [*self.eng._bg, getattr(self.eng.store, "_writer", None)]
        for t in [t for t in tasks if t is not None and not t.done()]:
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        if isinstance(self.eng.store, LocalStore):
            self.eng.store.file.close()
        self.eng.localdb.close()

    async def run_until(self, t: datetime) -> None:
        """A minute at a time: the fake clock does not wait for worker threads (the event
        log, the rows file), so give a poll in progress up to a second of real time to finish.
        No longer: it may itself be waiting for the fake clock."""
        while self.clock.now() < t:
            await self.clock.run_until(min(t, self.clock.now() + MIN))
            for _ in range(200):
                if not self.eng._lock.locked():
                    break
                await asyncio.sleep(0.005)

    async def pushes(self) -> list[dict[str, Any]]:
        events = await self.eng.event_log.since(0) or []
        return [e.payload for e in events if e.type == "alert"]


async def ceo_exit_day(tmp_path: Path, backend: str, how: str) -> tuple[Laptop, list[Any]]:
    """CEO exit at 13:00, restarts 45 minutes and 4 hours after the push, new coverage after
    each one. The first restart is long enough that the 30-minute news overlap no longer
    brings the first articles back."""
    lap = Laptop(tmp_path, uk(*DAY, 12), backend)
    at = uk(*DAY, 13)
    say(lap.market, at, "Reuters", "Apple CEO Tim Cook to step down in January")
    say(lap.market, at + MIN, "Bloomberg", "Tim Cook steps down as Apple CEO")
    # two newsrooms in their own words: enough for a push if the story were forgotten
    for later, who in ((90 * MIN, "Apple Inc"), (260 * MIN, "Apple board")):
        say(lap.market, at + later, "Reuters", f"{who}: CEO Tim Cook to step down in January")
        say(lap.market, at + later + MIN, "Bloomberg", f"Tim Cook steps down as {who} CEO")
    await lap.start()
    await lap.run_until(at + 10 * MIN)
    first = await lap.pushes()
    assert len(first) == 1 and "Cook" in first[0]["reason"]
    pushed_at = datetime.fromisoformat(first[0]["created_at"])
    for wait in (45 * MIN, 240 * MIN):
        await lap.run_until(pushed_at + wait)
        await (lap.kill() if how == "kill" else lap.eng.stop())
        lap.clock.advance(20)
        await lap.start()
    await lap.run_until(at + 300 * MIN)
    return lap, await lap.pushes()


@pytest.mark.parametrize("how", [pytest.param("stop", marks=pytest.mark.slow), "kill"])
async def test_ceo_exit_is_pushed_once_over_two_restarts(tmp_path: Path, how: str) -> None:
    lap, pushes = await ceo_exit_day(tmp_path, "auto", how)
    assert [p["kind"] for p in pushes] == ["critical_news"]
    ceo = [s for s in await lap.eng.store.stories(uk(*DAY, 0)) if s.ticker == "AAPL"]
    assert len(ceo) == 1 and len(ceo[0].article_ids) == 6  # the later articles joined it
    await lap.eng.stop()


@pytest.mark.slow
async def test_the_same_day_without_the_file_pushes_again(tmp_path: Path) -> None:
    """The control: it shows that the day above does test the file."""
    lap, pushes = await ceo_exit_day(tmp_path, "memory", "stop")
    assert type(lap.eng.store) is InMemoryStore and not (lap.state / ROWS_FILE).exists()
    assert len(pushes) > 1
    await lap.eng.stop()


async def test_restart_keeps_every_kind_of_row(tmp_path: Path) -> None:
    lap = Laptop(tmp_path, uk(*DAY, 14))
    lap.market.set_move("NVDA", uk(*DAY, 14, 40), -5.0)
    say(lap.market, uk(*DAY, 14, 30), "Reuters", "Apple CEO Tim Cook to step down in January")
    await lap.start()
    await lap.run_until(uk(*DAY, 15, 30))

    async def counts() -> dict[str, int]:
        s, since = lap.eng.store, uk(*DAY, 0)
        now = lap.clock.now()
        return {
            "stories": len(await s.stories(since)),
            "articles": len(await s.recent_articles("AAPL", since)),
            "alerts": len(await s.alerts()),
            "digests": int(await s.latest_digest() is not None),
            "ticks": len(await s.ticks("NVDA", since, now)),
            "bars": len(await s.bars("NVDA", "1m", since, now)),
        }

    await lap.eng.digest_if_due(lap.clock.now(), restarted=True)
    assert await lap.eng.store.flush()
    before = await counts()
    await lap.kill()
    await lap.start()
    after = await counts()
    assert after["stories"] and after["alerts"] and after["ticks"] and after["bars"]
    assert all(after[k] >= n for k, n in before.items()), (before, after)
    await lap.eng.stop()


async def test_killed_between_the_row_and_the_push_still_reaches_danny(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The alert exists, its event does not. A saved row would block it for good."""
    lap = Laptop(tmp_path, uk(*DAY, 12))
    say(lap.market, uk(*DAY, 13), "Reuters", "Apple CEO Tim Cook to step down in January")
    say(lap.market, uk(*DAY, 13, 1), "Bloomberg", "Tim Cook steps down as Apple CEO")
    await lap.start()
    reached = asyncio.Event()

    async def never(*_: Any) -> None:
        reached.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as m:
        m.setattr(lap.eng, "_publish", never)
        while not reached.is_set():
            await lap.run_until(lap.clock.now() + timedelta(seconds=1))
        assert await lap.eng.store.flush()
        await lap.kill()
    assert [a["tier"] for a in await saved(lap, "alerts")] == ["digest"]  # the 13:00 row
    await lap.start()
    await lap.run_until(uk(*DAY, 14))
    assert [p["kind"] for p in await lap.pushes()] == ["critical_news"]
    await lap.eng.stop()


async def saved(lap: Laptop, kind: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(lap.state / ROWS_FILE)
    try:
        rows = conn.execute("SELECT doc FROM docs WHERE kind = ?", (kind,)).fetchall()
    finally:
        conn.close()
    return [json.loads(d) for (d,) in rows]


async def test_a_file_that_refuses_writes_stops_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the rows file fails (a full disk would stop local.sqlite3 too): prices, news and the push go on, one warning, and once
    there is room again everything that was missed is written."""
    lap = Laptop(tmp_path, uk(*DAY, 12))
    say(lap.market, uk(*DAY, 13), "Reuters", "Apple CEO Tim Cook to step down in January")
    say(lap.market, uk(*DAY, 13, 1), "Bloomberg", "Tim Cook steps down as Apple CEO")
    await lap.start()
    await lap.run_until(uk(*DAY, 12, 10))
    assert (await lap.eng.health())["store"]["ok"] is True

    def full(*_: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with capture_logs() as logs, monkeypatch.context() as m:
        m.setattr(lap.eng.store.file, "write", full)
        await lap.run_until(uk(*DAY, 13, 30))
        health = await lap.eng.health()
        assert health["degraded"] is True
        assert health["store"]["mode"] == "local_file" and health["store"]["ok"] is False
        assert "disk is full" in health["store"]["last_error"]
        assert health["last_price_poll"] >= uk(*DAY, 13, 28)
        assert len(await lap.pushes()) == 1
        assert health["supervisor"]["alive"] is True
    assert [e["event"] for e in logs].count("store.file_write_failed") == 1
    await lap.run_until(uk(*DAY, 13, 40))
    assert await lap.eng.store.flush()
    assert (await lap.eng.health())["store"] == {
        "mode": "local_file",
        "ok": True,
        "outbox_depth": 0,
        "file": ROWS_FILE,
        "unsaved_rows": 0,
        "last_error": None,
    }
    assert len(await saved(lap, "stories")) == 1
    assert [a["tier"] for a in await saved(lap, "alerts") if a.get("seq")] == ["interrupt"]
    await lap.eng.stop()


@pytest.mark.parametrize("name", [ROWS_FILE, "local.sqlite3"])
async def test_a_damaged_file_is_kept_aside_and_the_engine_starts(
    tmp_path: Path, name: str
) -> None:
    lap = Laptop(tmp_path, uk(*DAY, 14))
    lap.state.mkdir()
    (lap.state / name).write_bytes(b"this is not a database" * 500)
    with capture_logs() as logs:
        await lap.start()
        await lap.run_until(uk(*DAY, 14, 10))
    kept = [e for e in logs if e["event"].endswith("file_set_aside")]
    assert [e["kept_as"] for e in kept] == [f"{name}.damaged-1"]
    assert (lap.state / f"{name}.damaged-1").read_bytes().startswith(b"this is not")
    health = await lap.eng.health()
    assert health["store"]["ok"] is True and health["last_price_poll"] is not None
    await lap.eng.stop()
