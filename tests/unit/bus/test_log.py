"""Event logs: monotonic seq, gaps reported, SQLite survives reopen (ARCH 12, 14.3)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from newsengine.bus.log import EventLog, MemoryEventLog, SqliteEventLog
from newsengine.localdb import LocalDB
from newsengine.models import BusEvent

T = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)


def ev(seq: int, type_: str = "alert") -> BusEvent:
    return BusEvent(seq=seq, type=type_, ts=T, payload={"n": seq, "at": T.isoformat()})


@pytest.fixture(params=["memory", "sqlite"])
def log(request: pytest.FixtureRequest) -> EventLog:
    return MemoryEventLog() if request.param == "memory" else SqliteEventLog(LocalDB())


async def test_append_since_and_last_seq(log: EventLog) -> None:
    assert isinstance(log, EventLog)
    assert log.last_seq() == 0
    assert await log.since(0) == []
    for i in (1, 2, 3):
        await log.append(ev(i))
    assert log.last_seq() == 3
    got = await log.since(1)
    assert got is not None and [e.seq for e in got] == [2, 3]
    assert got[0].payload == {"n": 2, "at": T.isoformat()}
    assert await log.since(3) == []
    assert await log.since(7) is None  # client ahead of the log: resync


async def test_seq_must_increase(log: EventLog) -> None:
    await log.append(ev(1))
    with pytest.raises(ValueError):
        await log.append(ev(1))


async def test_sqlite_log_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "local.sqlite3"
    db = LocalDB(path)
    log = SqliteEventLog(db)
    for i in (1, 2, 3):
        await log.append(ev(i))
    db.close()
    log2 = SqliteEventLog(LocalDB(path))
    assert log2.last_seq() == 3
    await log2.append(ev(4))
    got = await log2.since(2)
    assert got is not None and [e.seq for e in got] == [3, 4]
    with pytest.raises(ValueError):
        await log2.append(ev(2))


async def test_sqlite_prune_reports_gap_and_keeps_seq(tmp_path: Path) -> None:
    path = tmp_path / "local.sqlite3"
    log = SqliteEventLog(LocalDB(path))
    for i in range(1, 11):
        await log.append(ev(i))
    assert await log.prune(keep_last=3) == 7
    assert await log.since(2) is None
    got = await log.since(7)
    assert got is not None and [e.seq for e in got] == [8, 9, 10]
    assert await log.prune(keep_last=0) == 3
    reopened = SqliteEventLog(LocalDB(path))
    assert reopened.last_seq() == 10  # numbering never restarts
    assert await reopened.since(10) == []
    assert await reopened.since(5) is None


async def test_bounded_memory_log_reports_gap() -> None:
    log = MemoryEventLog(maxlen=3)
    for i in range(1, 6):
        await log.append(ev(i))
    assert await log.since(1) is None
    got = await log.since(2)
    assert got is not None and [e.seq for e in got] == [3, 4, 5]
