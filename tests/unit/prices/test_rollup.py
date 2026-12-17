"""Bar rollups: OHLCV, idempotence, TTL per resolution (ARCH 8, 14.4) [D-12, O-12]."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from newsengine.models import BarRes, PriceTick, Session
from newsengine.prices.rollup import bars_to_bars, bucket_start, ticks_to_bars

T = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)  # 10:00 ET


def tick(seconds: float, price: float, symbol: str = "NVDA", volume: float = 10) -> PriceTick:
    return PriceTick(
        ts=T + timedelta(seconds=seconds),
        symbol=symbol,
        source="finnhub",
        price=price,
        volume=volume,
        session=Session.REGULAR,
    )


TICKS = [
    tick(40, 99.0),
    tick(5, 100.0),
    tick(20, 102.0),
    tick(55, 101.0),
    tick(65, 103.0),
    tick(10, 50.0, symbol="AAPL"),
]


def test_ohlcv_from_ticks() -> None:
    bars = ticks_to_bars(TICKS, "1m")
    aapl, nvda1, nvda2 = bars
    assert aapl.symbol == "AAPL" and aapl.n == 1
    assert (nvda1.t, nvda1.o, nvda1.h, nvda1.l, nvda1.c, nvda1.n) == (
        T,
        100.0,
        102.0,
        99.0,
        101.0,
        4,
    )
    assert nvda1.v == 40 and nvda1.session is Session.REGULAR and nvda1.res is BarRes.M1
    assert (nvda2.t, nvda2.o, nvda2.c, nvda2.n) == (T + timedelta(minutes=1), 103.0, 103.0, 1)


def test_rollup_idempotent() -> None:
    first = ticks_to_bars(TICKS)
    again = ticks_to_bars(list(reversed(TICKS)))
    assert first == again
    assert [b.bar_id for b in first] == [b.bar_id for b in again]
    assert first[1].bar_id == "NVDA|1m|2026-12-17T15:00:00Z"
    five = bars_to_bars(first, "5m")
    assert five == bars_to_bars(list(reversed(first)), BarRes.M5)
    nvda5 = next(b for b in five if b.symbol == "NVDA")
    assert (nvda5.o, nvda5.h, nvda5.l, nvda5.c, nvda5.n, nvda5.v) == (
        100.0,
        103.0,
        99.0,
        103.0,
        5,
        50,
    )
    day = bars_to_bars(bars_to_bars(five, "1h"), "1d")
    assert [b.symbol for b in day] == ["AAPL", "NVDA"]


def test_expire_at_per_resolution() -> None:
    m1 = ticks_to_bars(TICKS, "1m")[1]
    assert m1.expire_at == m1.t + timedelta(days=14)
    m5 = bars_to_bars([m1], "5m")[0]
    assert m5.expire_at == m5.t + timedelta(days=31)
    h1 = bars_to_bars([m5], "1h")[0]
    assert h1.expire_at == h1.t + timedelta(days=92)
    d1 = bars_to_bars([h1], "1d")[0]
    assert d1.expire_at is None  # kept forever
    assert d1.t == datetime(2026, 12, 17, 5, 0, tzinfo=UTC)  # New York midnight


def test_buckets_and_guards() -> None:
    late = datetime(2026, 12, 18, 3, 30, tzinfo=UTC)  # 22:30 ET on the 17th
    assert bucket_start(late, "1d") == datetime(2026, 12, 17, 5, 0, tzinfo=UTC)
    assert bucket_start(T + timedelta(minutes=7, seconds=9), "5m") == T + timedelta(minutes=5)
    assert bucket_start(T + timedelta(minutes=59), "1h") == T
    with pytest.raises(ValueError):
        bars_to_bars(ticks_to_bars(TICKS, "5m"), "1m")
    mixed = [tick(0, 1.0), tick(30, 2.0).model_copy(update={"session": Session.PRE})]
    assert ticks_to_bars(mixed)[0].session is None
