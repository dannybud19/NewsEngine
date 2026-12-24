"""LocalStore: the SQLite copy of the rows (O-88). The Store rules themselves run in
tests/contract with the ``local`` backend, which also reads the file back after each test."""

from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.engine.retention import TIER_AGES, RetentionJob
from newsengine.localdb import LocalDB, set_aside
from newsengine.models import BarRes, IngestState, LatestPrice, PriceBar, PriceTick, Session, Tier
from newsengine.store import local
from newsengine.store.local import RETRY_ROWS, LocalStore
from tests.conftest import REPO_ROOT
from tests.contract.conftest import held_rows
from tests.unit.store.test_durable import NOW, alert, art, story

FULL = sqlite3.OperationalError("database or disk is full")


def tick(n: int, **kw: Any) -> PriceTick:
    at = NOW + timedelta(minutes=n)
    base = {"ts": at, "symbol": "NVDA", "source": "f", "price": 100, "session": Session.REGULAR}
    return PriceTick(**{**base, **kw})


async def opened(path: Path) -> LocalStore:
    s = LocalStore(path)
    await s.init()
    return s


async def fill(s: LocalStore) -> None:
    await s.add_ticks([tick(n) for n in range(3)])
    await s.upsert_bars([PriceBar(symbol="NVDA", res=BarRes.M1, t=NOW, o=1, h=2, l=1, c=2)])
    await s.set_latest(
        LatestPrice(symbol="NVDA", price=100, as_of=NOW, source="f", session=Session.REGULAR)
    )
    for n in range(3):
        await s.upsert_article(art(n))
        await s.upsert_story(story(n))
        await s.add_alert(alert(n + 1))
    await s.set_ingest_state(IngestState(key="news:finnhub", watermark=NOW))


def doc_count(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0])
    finally:
        conn.close()


# ------------------------------------------------------------------ what survives
async def test_retired_key_and_late_delivery_mark_survive(tmp_path: Path) -> None:
    s = await opened(tmp_path / "rows.sqlite3")
    await s.add_alert(alert(1))
    await s.update_alert(alert(1, story_id="other"))  # its first dedupe key is retired
    await s.restore_alert(alert(1, story_id="other", delivered={"digest": NOW}))
    await s.close()
    s = await opened(s.file.path)
    [row] = await s.alerts()
    assert row.delivered == {"digest": NOW}
    assert await s.add_alert(alert(9, story_id="s1")) is False
    await s.close()


async def test_interrupt_is_saved_only_once_it_was_sent(tmp_path: Path) -> None:
    s = await opened(tmp_path / "rows.sqlite3")
    unsent = alert(1, seq=None)
    await s.add_alert(unsent)
    await s.add_alert(alert(2, seq=None, tier=Tier.DIGEST))
    await s.add_alert(alert(3, seq=None, is_backfill=True))  # never sent: digest only
    assert await s.flush()
    other = await opened(s.file.path)
    assert {a.id for a in await other.alerts()} == {"al2", "al3"}
    await other.close()
    await s.update_alert(unsent.model_copy(update={"seq": 7}))
    await s.close()
    other = await opened(s.file.path)
    assert {a.id for a in await other.alerts()} == {"al1", "al2", "al3"}
    await other.close()


def test_kill_dash_nine_keeps_what_was_written(tmp_path: Path) -> None:
    """A real process, writing without pause, killed with SIGKILL. The file must open, and
    hold a prefix of the batches: never a story without the article written before it."""
    script = """
import asyncio, sys
from pathlib import Path
from newsengine.store.local import LocalStore
from tests.unit.store.test_durable import art, story

async def main():
    s = LocalStore(Path(sys.argv[1]))
    await s.init()
    for n in range(1_000_000):
        await s.upsert_article(art(n))
        await s.upsert_story(story(n))
        if n % 20 == 0:
            assert await s.flush()
            print(n, flush=True)

asyncio.run(main())
"""
    path = tmp_path / "rows.sqlite3"
    with subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stdout is not None
        last = -1
        while last < 200:
            line = proc.stdout.readline()
            if line.strip().isdigit():
                last = int(line)
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)

    async def check() -> None:
        with capture_logs() as logs:
            s = await opened(path)
        assert [e for e in logs if e["log_level"] == "warning"] == []
        stories = {int(i[1:]) for i in s._stories}
        articles = {a.title for a in s._articles.values()}
        assert set(range(last + 1)) <= stories  # everything reported as saved
        assert {f"Headline {n}" for n in stories} == articles
        await s.close()

    asyncio.run(check())


# ------------------------------------------------------------------ bad files and rows
async def test_one_bad_row_is_skipped(tmp_path: Path) -> None:
    s = await opened(tmp_path / "rows.sqlite3")
    await fill(s)
    await s.close()
    conn = sqlite3.connect(s.file.path)
    conn.execute("UPDATE docs SET doc = '{\"id\":' WHERE kind = 'stories' AND id = 's1'")
    conn.execute("UPDATE docs SET doc = CAST(x'ff00ff' AS TEXT) WHERE kind='alerts' AND id='al2'")
    conn.execute("INSERT INTO docs VALUES ('from_the_future', 'x', '{}')")
    conn.commit()
    conn.close()
    with capture_logs() as logs:
        again = await opened(s.file.path)
    [warned] = [e for e in logs if e["log_level"] == "warning"]
    assert warned["event"] == "store.rows_skipped" and warned["count"] == 3
    assert set(again._stories) == {"s0", "s2"} and set(again._alerts) == {"al1", "al3"}
    assert len(again._articles) == 3 and again.status()["ok"] is True
    await again.close()


async def test_damage_in_the_middle_keeps_the_rows_before_it(tmp_path: Path) -> None:
    s = await opened(tmp_path / "rows.sqlite3")
    for n in range(3000):
        await s.upsert_article(art(n))
    await s.close()
    size = s.file.path.stat().st_size
    with s.file.path.open("r+b") as f:
        f.seek(size // 2)
        f.write(os.urandom(40_960))
    with capture_logs() as logs:
        again = await opened(s.file.path)
    [warned] = [e for e in logs if e["log_level"] == "warning"]
    assert warned["event"] == "store.file_set_aside"
    assert warned["kept_as"] == "rows.sqlite3.damaged-1"
    kept = len(again._articles)
    assert 100 < kept < 3000 and warned["rows_recovered"] == kept
    await again.close()
    third = await opened(s.file.path)  # the recovered rows are in the new file
    assert len(third._articles) == kept
    await third.close()


async def test_a_file_that_cannot_be_opened_is_set_aside(tmp_path: Path) -> None:
    path = tmp_path / "rows.sqlite3"
    path.mkdir()  # root ignores file modes, so a folder stands in for "no permission"
    s = await opened(path)
    assert (tmp_path / "rows.sqlite3.damaged-1").is_dir() and path.is_file()
    await fill(s)
    assert await s.flush()
    await s.close()


async def test_no_file_at_all_runs_from_memory(tmp_path: Path) -> None:
    (tmp_path / "state").write_text("a file where the folder should be")
    s = await opened(tmp_path / "state" / "rows.sqlite3")
    await fill(s)
    assert await s.flush() is False and await s.ping() is False
    assert len(await s.recent_articles("NVDA", NOW - timedelta(days=9))) == 3
    await s.close()


def test_set_aside_takes_the_log_and_never_overwrites(tmp_path: Path) -> None:
    path = tmp_path / "x.sqlite3"
    for n in (1, 2):
        path.write_text(f"db{n}")
        Path(f"{path}-wal").write_text(f"wal{n}")
        kept = set_aside(path)
        assert kept.name == f"x.sqlite3.damaged-{n}" and kept.read_text() == f"db{n}"
        assert Path(f"{kept}-wal").read_text() == f"wal{n}"
        assert not path.exists() and not Path(f"{path}-wal").exists()


async def test_a_locked_file_is_never_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local, "LOCK_WAIT_S", 0.05)
    s = await opened(tmp_path / "rows.sqlite3")
    await s.upsert_article(art(1))
    await s.close()
    other = sqlite3.connect(s.file.path, isolation_level=None)
    other.execute("PRAGMA journal_mode=DELETE")  # in WAL mode a writer never blocks a reader
    other.execute("BEGIN EXCLUSIVE")
    again = await opened(s.file.path)
    assert "locked" in str(again.status()["last_error"])
    other.execute("ROLLBACK")
    other.close()
    await again.upsert_article(art(2))
    await again.close()
    assert not list(tmp_path.glob("*.damaged-*"))
    assert doc_count(s.file.path) == 2  # the row nobody could read is still there


def test_local_db_with_a_damaged_page_starts_again(tmp_path: Path) -> None:
    db = LocalDB(tmp_path / "local.sqlite3")
    for n in range(2000):
        db.kv_set(f"k{n}", "x" * 100)
    db.close()
    with Path(db.path).open("r+b") as f:
        f.seek(Path(db.path).stat().st_size // 2)
        f.write(os.urandom(20_000))
    with capture_logs() as logs:
        again = LocalDB(db.path)
    assert [e["event"] for e in logs] == ["localdb.file_set_aside"]
    assert again.kv_get("k1") is None
    again.kv_set("k1", "new")
    again.close()


# ------------------------------------------------------------------ a disk in trouble
async def test_failed_writes_are_kept_logged_once_and_written_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await opened(tmp_path / "rows.sqlite3")
    sizes: list[int] = []

    def full(docs: list[Any]) -> None:
        sizes.append(len(docs))
        raise FULL

    with capture_logs() as logs, monkeypatch.context() as m:
        m.setattr(s.file, "write", full)
        for n in range(3):
            await s.add_ticks([tick(n * 1000 + k) for k in range(300)])
            assert await s.flush() is False
        await s.expire(NOW + timedelta(days=15))  # some of the waiting rows are now deletes
        assert await s.ping() is False and s.status()["last_error"].endswith("disk is full")
    assert [e["event"] for e in logs] == ["store.file_write_failed"]
    assert max(sizes[1:]) == RETRY_ROWS  # a broken disk is tried with a few rows only
    with capture_logs() as logs:
        await s.upsert_article(art(1))
        assert await s.flush() and await s.ping()
    assert [e["event"] for e in logs] == ["store.file_writes_again"]
    await s.close()
    again = await opened(s.file.path)
    assert held_rows(again) == held_rows(s)
    await again.close()


async def test_a_slow_disk_does_not_hold_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await opened(tmp_path / "rows.sqlite3")
    release, write = threading.Event(), s.file.write

    def stuck(docs: Any) -> None:
        release.wait(20)
        write(docs)

    monkeypatch.setattr(s.file, "write", stuck)
    began = time.perf_counter()
    await fill(s)
    await asyncio.sleep(0)
    await fill(s)
    assert await s.add_alert(alert(8)) is True
    assert time.perf_counter() - began < 5  # nothing above waited for the disk
    release.set()
    await s.close()
    assert doc_count(s.file.path) == 3 + 1 + 1 + 3 + 3 + 4 + 1


# ------------------------------------------------------------------ retention
async def test_tiers_apply_to_the_file(tmp_path: Path) -> None:
    clock = FakeClock(NOW)
    s = await opened(tmp_path / "rows.sqlite3")
    await fill(s)
    await RetentionJob(s, clock, symbols=["NVDA"]).run()  # ticks become bars
    await s.upsert_article(art(7, snippet="a snippet", embedding=[0.1] * 384, embedder="minilm"))
    assert await s.flush()
    for n, age in enumerate(TIER_AGES.values(), 1):
        clock.advance((NOW + age + timedelta(days=1) - clock.now()).total_seconds())
        await RetentionJob(s, clock, symbols=["NVDA"]).run()
        assert await s.flush()
        s = await opened(s.file.path)  # the next step works on what a restart read back
        assert {a.tier for a in s._articles.values()} == {n}
        assert {x.tier for x in s._stories.values()} == {n}
        assert {a.tier_retention for a in s._alerts.values()} == {n}
        assert s._ticks == {}
    assert {b.res for b in s._bars.values()} == {BarRes.D1}
    row = s._articles[art(7).id]
    assert row.embedding is None and row.snippet is None
    assert row.canonical_url and row.title and row.one_line  # D-12: kept for good
    await s.close()
