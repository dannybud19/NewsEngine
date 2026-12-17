"""LocalDB: WAL mode, tables, sync and async access (ARCH 14.3)."""

from __future__ import annotations

from pathlib import Path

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
