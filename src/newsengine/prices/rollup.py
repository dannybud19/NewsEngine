"""Bar rollups: ticks -> 1m, then 1m -> 5m -> 1h -> 1d (ARCH 8, 14.4, 15) [D-12, O-12].

Pure functions, no I/O, no clock. Every bar has a deterministic ``_id`` (``PriceBar.bar_id``,
``"SYM|res|ISO"``), so running a rollup twice upserts the same documents (idempotent).

Buckets: 1m, 5m and 1h are aligned in UTC (New York offsets are whole hours); a 1d bar is the
New York calendar date, stamped at New York midnight. ``expire_at`` follows the TTLs in
ARCH 14.4: 1m +14 d, 5m +31 d, 1h +92 d, 1d kept forever (None).

A rollup 1d bar is NOT the regular-session close: its ``c`` is the last tick of the day,
after-hours included. It always has ``session=None`` and ``PriceBook.seed_close_bar`` refuses
it; the reference close comes from a provider's dated close, our own close print, or a
provider 1d bar (ARCH 7.2 step 2).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, time, timedelta

from newsengine.models import NEW_YORK, BarRes, PriceBar, PriceTick, Session

TTL: dict[BarRes, timedelta | None] = {
    BarRes.M1: timedelta(days=14),
    BarRes.M5: timedelta(days=31),
    BarRes.H1: timedelta(days=92),
    BarRes.D1: None,
}
_ORDER = [BarRes.M1, BarRes.M5, BarRes.H1, BarRes.D1]
_MINUTES = {BarRes.M1: 1, BarRes.M5: 5, BarRes.H1: 60}


def bucket_start(t: datetime, res: BarRes | str) -> datetime:
    res = BarRes(res)
    t = t.astimezone(UTC)
    if res is BarRes.D1:
        local = t.astimezone(NEW_YORK).date()
        return datetime.combine(local, time(0, 0), tzinfo=NEW_YORK).astimezone(UTC)
    step = _MINUTES[res]
    minutes = (t.hour * 60 + t.minute) // step * step
    return t.replace(hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0)


def expire_for(res: BarRes | str, t: datetime) -> datetime | None:
    ttl = TTL[BarRes(res)]
    return None if ttl is None else t + ttl


def _one_session(sessions: Iterable[Session | None]) -> Session | None:
    found = set(sessions)
    return found.pop() if len(found) == 1 else None


def _bar_session(res: BarRes, sessions: Iterable[Session | None]) -> Session | None:
    """A rollup 1d bar never claims a session: its ``c`` is the day's last tick, after-hours
    included, so it must not be mistaken for the regular close [review #16 item 8]."""
    return None if res is BarRes.D1 else _one_session(sessions)


def ticks_to_bars(ticks: Sequence[PriceTick], res: BarRes | str = BarRes.M1) -> list[PriceBar]:
    """OHLCV per symbol per bucket: open = first tick, close = last, n = tick count."""
    res = BarRes(res)
    groups: dict[tuple[str, datetime], list[PriceTick]] = {}
    for tick in sorted(ticks, key=lambda k: (k.symbol, k.ts)):
        groups.setdefault((tick.symbol, bucket_start(tick.ts, res)), []).append(tick)
    bars = []
    for (symbol, start), group in sorted(groups.items()):
        prices = [k.price for k in group]
        bars.append(
            PriceBar(
                symbol=symbol,
                res=res,
                t=start,
                o=prices[0],
                h=max(prices),
                l=min(prices),
                c=prices[-1],
                v=sum(k.volume or 0.0 for k in group),
                n=len(group),
                session=_bar_session(res, (k.session for k in group)),
                expire_at=expire_for(res, start),
            )
        )
    return bars


def bars_to_bars(bars: Sequence[PriceBar], res: BarRes | str) -> list[PriceBar]:
    """Roll finer bars up into ``res`` (e.g. 1m -> 5m). Inputs must be finer than ``res``."""
    res = BarRes(res)
    groups: dict[tuple[str, datetime], list[PriceBar]] = {}
    for bar in sorted(bars, key=lambda b: (b.symbol, b.t)):
        if _ORDER.index(bar.res) >= _ORDER.index(res):
            raise ValueError(f"cannot roll {bar.res.value} bars up into {res.value}")
        groups.setdefault((bar.symbol, bucket_start(bar.t, res)), []).append(bar)
    out = []
    for (symbol, start), group in sorted(groups.items()):
        out.append(
            PriceBar(
                symbol=symbol,
                res=res,
                t=start,
                o=group[0].o,
                h=max(b.h for b in group),
                l=min(b.l for b in group),
                c=group[-1].c,
                v=sum(b.v for b in group),
                n=sum(b.n for b in group),
                session=_bar_session(res, (b.session for b in group)),
                expire_at=expire_for(res, start),
            )
        )
    return out
