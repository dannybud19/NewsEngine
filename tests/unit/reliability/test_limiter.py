"""ProviderLimiter and QuotaCounter (ARCH 6) [O-08, O-38, O-46]."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from newsengine.clock import FakeClock, SystemClock
from newsengine.localdb import LocalDB
from newsengine.reliability.limiter import ProviderLimiter, QuotaCounter


@pytest.fixture
def db() -> Iterator[LocalDB]:
    conn = LocalDB(":memory:")
    yield conn
    conn.close()


def test_quota_persists_across_instances(db: LocalDB, fake_clock: FakeClock) -> None:
    q = QuotaCounter(db, "finnhub", 100, clock=fake_clock)
    for _ in range(10):
        assert q.try_consume()
    again = QuotaCounter(db, "finnhub", 100, clock=fake_clock)
    assert again.used == 10 and again.left == 90
    assert QuotaCounter(db, "alpaca", 100, clock=fake_clock).used == 0


def test_quota_persists_across_reopen(tmp_path, fake_clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "q.db"
    first = LocalDB(path)
    QuotaCounter(first, "massive", 50, clock=fake_clock).try_consume(7)
    first.close()
    second = LocalDB(path)
    assert QuotaCounter(second, "massive", 50, clock=fake_clock).used == 7
    second.close()


def test_reserve_kept_for_backfill(db: LocalDB, fake_clock: FakeClock) -> None:
    q = QuotaCounter(db, "finnhub", 100, clock=fake_clock)
    assert q.try_consume(90)
    assert q.used == 90
    assert q.try_consume() is False  # normal calls stop at 90%
    assert q.has_room() is False
    assert q.try_consume(reserve_ok=True) is True
    assert q.try_consume(9, reserve_ok=True) is True
    assert q.try_consume(reserve_ok=True) is False  # hard limit
    assert q.left == 0


def test_quota_resets_utc_midnight(db: LocalDB) -> None:
    clock = FakeClock(datetime(2026, 12, 17, 23, 59, tzinfo=UTC))
    q = QuotaCounter(db, "finnhub", 10, clock=clock)
    assert q.try_consume(9)
    assert not q.try_consume()
    clock.advance(timedelta(minutes=1).total_seconds())
    assert q.used == 0 and q.try_consume()


def test_unlimited_quota_still_counts(db: LocalDB, fake_clock: FakeClock) -> None:
    q = QuotaCounter(db, "edgar", None, clock=fake_clock)
    assert q.try_consume(1000) and q.used == 1000 and q.left is None and q.normal_limit is None


def test_bad_reserve_rejected(db: LocalDB, fake_clock: FakeClock) -> None:
    with pytest.raises(ValueError):
        QuotaCounter(db, "x", 10, reserve_pct=1.0, clock=fake_clock)


async def test_limiter_never_blocks_under_fake_clock(fake_clock: FakeClock) -> None:
    lim = ProviderLimiter(1, 60, fake_clock)  # 1 per minute: would block live
    start = fake_clock.now()
    for _ in range(1000):
        assert lim.has_capacity()
        async with lim:
            pass
    assert fake_clock.now() == start and not lim.live


async def test_limiter_uses_aiolimiter_live() -> None:
    lim = ProviderLimiter.per_minute(2, SystemClock())
    assert lim.live
    async with lim:
        pass
    async with lim:
        pass
    assert lim.has_capacity() is False


def test_refund_never_goes_negative(db: LocalDB, fake_clock: FakeClock) -> None:
    q = QuotaCounter(db, "finnhub", 100, clock=fake_clock)
    q.try_consume(3)
    q.refund(2)
    assert q.used == 1
    q.refund(5)
    assert q.used == 0


def test_failed_counter_write_is_kept_in_memory(
    db: LocalDB, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B4: a full disk must not fail a provider call, nor lift the daily limit."""
    q = QuotaCounter(db, "finnhub", 10, clock=fake_clock)
    assert q.try_consume(2)
    with monkeypatch.context() as m:

        def full(*args: object) -> int:
            raise sqlite3.OperationalError("database or disk is full")

        m.setattr(db, "execute_sync", full)
        assert all(q.try_consume() for _ in range(7))
        assert q.used == 9 and not q.try_consume()  # 10% reserve still kept
        q.refund(1)
        assert q.used == 8
        m.setattr(db, "fetch_sync", full)
        assert q.used == 8
    assert q.try_consume()  # writes work again: nothing is lost
    assert QuotaCounter(db, "finnhub", 10, clock=fake_clock).used == 9
