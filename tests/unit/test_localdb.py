"""LocalDB: WAL mode, tables, sync and async access (ARCH 14.3)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from newsengine.localdb import LocalDB


def test_wal_mode_enabled(tmp_path: Path) -> None:
    db = LocalDB(tmp_path / "state" / "local.db")
    try:
        assert db.journal_mode == "wal"
        assert db.fetch_sync("PRAGMA journal_mode")[0][0] == "wal"
    finally:
        db.close()


def test_tables_created() -> None:
    db = LocalDB(":memory:")
    names = {r[0] for r in db.fetch_sync("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"quota", "bus_events", "outbox", "kv"} <= names
    db.close()


async def test_async_execute_and_fetch(tmp_path: Path) -> None:
    db = LocalDB(tmp_path / "a.db")
    changed = await db.execute(
        "INSERT INTO bus_events (seq, type, ts, payload) VALUES (?, ?, ?, ?)",
        (1, "alert", "2026-12-17T14:30:00Z", "{}"),
    )
    assert changed == 1
    assert await db.fetch("SELECT seq, type FROM bus_events") == [(1, "alert")]
    db.close()


def test_kv_roundtrip_and_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "kv.db"
    db = LocalDB(path)
    assert db.kv_get("x") is None
    db.kv_set("x", "1")
    db.kv_set("x", "2")
    db.close()
    again = LocalDB(path)
    assert again.kv_get("x") == "2"
    again.close()


def test_process_exit_does_not_join_blocked_recovery() -> None:
    # Even shutdown(wait=False) on an executor joins its workers at interpreter exit.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio
import sqlite3
from threading import Event
from newsengine.localdb import LocalDB

async def probe():
    db = LocalDB()
    entered = Event()
    connect = sqlite3.connect

    def stall(*args, **kwargs):
        entered.set()
        Event().wait(5)
        return connect(*args, **kwargs)

    sqlite3.connect = stall
    opening = asyncio.create_task(db.open_recovery())
    while not entered.is_set():
        await asyncio.sleep(0.001)
    db.close()
    opening.cancel()

asyncio.run(probe())
""",
        ],
        check=True,
        timeout=3,
    )


async def test_close_cancels_continuation_of_inflight_copy() -> None:
    db = LocalDB()
    await db.open_recovery()
    read = asyncio.Event()
    resume = asyncio.Event()

    async def copy() -> None:
        assert await db.recovery.read_cache("SELECT v FROM kv WHERE k = ?", ("key",)) == []
        read.set()
        await resume.wait()
        await db.recovery.save_cache("key", "value")

    pending = asyncio.create_task(copy())
    await asyncio.wait_for(read.wait(), timeout=2)
    db.close()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
