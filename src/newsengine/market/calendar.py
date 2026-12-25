"""NYSE calendar: trading days, regular and extended hours, reference close (ARCH 5) [O-10, D-16].

All market maths is done in ``America/New_York`` (``zoneinfo`` handles DST); every datetime
going in or out is tz-aware and stored as UTC.

Two implementations share :class:`_CalendarBase`, which turns "regular hours for a date" into
sessions, extended windows, the previous regular close and the session day:

- :class:`PandasMarketCalendar` wraps ``pandas_market_calendars`` (XNYS), precomputed into a
  dict once so lookups are cheap; kept for holiday correctness [O-46].
- :class:`StaticCalendar` is the 2026/2027 table from research 06, the test double and the
  fallback if pandas cannot be imported.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from newsengine.models import Session

NY = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
SESSION_DAY_START = time(4, 0)  # day boundary for ladders and budgets (ARCH 5)
_LOOKBACK_DAYS = 30  # far longer than any modern NYSE closure (the longest, 2001, was 4 days)


def _hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _require_aware(t: datetime) -> None:
    if t.tzinfo is None or t.utcoffset() is None:
        raise ValueError(f"naive datetime not allowed: {t!r}")


def ny_datetime(d: date, t: time) -> datetime:
    """A New York wall time on ``d`` as a UTC datetime."""
    return datetime.combine(d, t, tzinfo=NY).astimezone(UTC)


@runtime_checkable
class MarketCalendar(Protocol):
    def session_at(self, t: datetime) -> Session: ...

    def is_trading_day(self, d: date) -> bool: ...

    def regular_hours(self, d: date) -> tuple[datetime, datetime] | None:
        """(open, close) in UTC, early-close aware; None when closed."""
        ...

    def extended_hours(self, d: date) -> tuple[datetime, datetime] | None:
        """04:00 to 20:00 ET, or 04:00 to 17:00 ET on early-close days; None when closed."""
        ...

    def previous_regular_close(self, t: datetime) -> datetime:
        """The latest regular-session close at or before ``t`` (the O-24 reference time)."""
        ...

    def session_day(self, t: datetime) -> date:
        """The New York date of ``t``, with the day boundary at 04:00 ET."""
        ...

    def next_session_change(self, t: datetime) -> datetime:
        """The next pre-market start, open, close or extended end after ``t``."""
        ...


class _CalendarBase:
    """Everything that follows from ``_regular(d)``; subclasses only answer that."""

    def __init__(
        self,
        *,
        pre: str = "04:00",
        post_end: str = "20:00",
        early_close_post_end: str = "17:00",
    ) -> None:
        self._pre = _hhmm(pre)
        self._post_end = _hhmm(post_end)
        self._early_post_end = _hhmm(early_close_post_end)

    def _regular(self, d: date) -> tuple[datetime, datetime] | None:  # pragma: no cover
        raise NotImplementedError

    # ------------------------------------------------------------ protocol
    def is_trading_day(self, d: date) -> bool:
        return self._regular(d) is not None

    def regular_hours(self, d: date) -> tuple[datetime, datetime] | None:
        return self._regular(d)

    def is_early_close(self, d: date) -> bool:
        hours = self._regular(d)
        return hours is not None and hours[1] < ny_datetime(d, REGULAR_CLOSE)

    def extended_hours(self, d: date) -> tuple[datetime, datetime] | None:
        if self._regular(d) is None:
            return None
        end = self._early_post_end if self.is_early_close(d) else self._post_end
        return ny_datetime(d, self._pre), ny_datetime(d, end)

    def session_at(self, t: datetime) -> Session:
        _require_aware(t)
        d = t.astimezone(NY).date()
        regular = self._regular(d)
        extended = self.extended_hours(d)
        if regular is None or extended is None:
            return Session.CLOSED
        open_, close = regular
        ext_start, ext_end = extended
        if t < ext_start or t >= ext_end:
            return Session.CLOSED
        if t < open_:
            return Session.PRE
        if t < close:
            return Session.REGULAR
        return Session.POST

    def previous_regular_close(self, t: datetime) -> datetime:
        _require_aware(t)
        d = t.astimezone(NY).date()
        for back in range(_LOOKBACK_DAYS + 1):
            regular = self._regular(d - timedelta(days=back))
            if regular is not None and regular[1] <= t:
                return regular[1]
        raise LookupError(f"no regular close within {_LOOKBACK_DAYS} days before {t}")

    def session_day(self, t: datetime) -> date:
        _require_aware(t)
        local = t.astimezone(NY)
        return (local - timedelta(hours=SESSION_DAY_START.hour)).date()

    def next_session_change(self, t: datetime) -> datetime:
        """The first boundary (pre start, open, close, extended end) strictly after ``t``."""
        _require_aware(t)
        d = t.astimezone(NY).date()
        for ahead in range(_LOOKBACK_DAYS + 1):
            day = d + timedelta(days=ahead)
            regular = self._regular(day)
            extended = self.extended_hours(day)
            if regular is None or extended is None:
                continue
            for boundary in (extended[0], regular[0], regular[1], extended[1]):
                if boundary > t:
                    return boundary
        raise LookupError(f"no session change within {_LOOKBACK_DAYS} days after {t}")


# ---------------------------------------------------------------- static table (research 06)

NYSE_HOLIDAYS: frozenset[date] = frozenset(
    {
        # 2026
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
        # 2027
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),
        date(2027, 7, 5),
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),
    }
)
NYSE_EARLY_CLOSES: frozenset[date] = frozenset(
    {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}
)
STATIC_YEARS = (2026, 2027)


class StaticCalendar(_CalendarBase):
    """Hand-written NYSE table for 2026 and 2027. Outside those years it falls back to
    "every weekday is a full day", which is only good enough for tests."""

    def _regular(self, d: date) -> tuple[datetime, datetime] | None:
        if d.weekday() >= 5 or d in NYSE_HOLIDAYS:
            return None
        close = EARLY_CLOSE if d in NYSE_EARLY_CLOSES else REGULAR_CLOSE
        return ny_datetime(d, REGULAR_OPEN), ny_datetime(d, close)


class PandasMarketCalendar(_CalendarBase):
    """XNYS schedule from ``pandas_market_calendars``, precomputed into a dict.

    ``start`` is passed in (the engine uses ``clock.now()``), so nothing here reads the wall
    clock. Dates outside the precomputed range are filled in one year at a time on demand.
    """

    def __init__(
        self,
        start: date,
        precompute_days: int = 400,
        *,
        pre: str = "04:00",
        post_end: str = "20:00",
        early_close_post_end: str = "17:00",
    ) -> None:
        super().__init__(pre=pre, post_end=post_end, early_close_post_end=early_close_post_end)
        import pandas_market_calendars as mcal

        self._cal: Any = mcal.get_calendar("XNYS")
        self._hours: dict[date, tuple[datetime, datetime]] = {}
        self._covered: list[tuple[date, date]] = []
        self._load(start - timedelta(days=_LOOKBACK_DAYS), start + timedelta(days=precompute_days))

    def _load(self, first: date, last: date) -> None:
        schedule = self._cal.schedule(start_date=first.isoformat(), end_date=last.isoformat())
        for opens, closes in zip(schedule["market_open"], schedule["market_close"], strict=True):
            open_ = opens.to_pydatetime().astimezone(UTC)
            close = closes.to_pydatetime().astimezone(UTC)
            self._hours[open_.astimezone(NY).date()] = (open_, close)
        self._covered.append((first, last))

    def _regular(self, d: date) -> tuple[datetime, datetime] | None:
        if not any(first <= d <= last for first, last in self._covered):
            self._load(date(d.year, 1, 1) - timedelta(days=_LOOKBACK_DAYS), date(d.year, 12, 31))
        return self._hours.get(d)


def make_calendar(
    start: date,
    *,
    prefer_pandas: bool = True,
    pre: str = "04:00",
    post_end: str = "20:00",
    early_close_post_end: str = "17:00",
) -> _CalendarBase:
    """The calendar the engine uses: pandas if importable, else the static table."""
    if prefer_pandas:
        try:
            return PandasMarketCalendar(
                start, pre=pre, post_end=post_end, early_close_post_end=early_close_post_end
            )
        except ImportError:  # pragma: no cover - depends on the environment
            pass
    return StaticCalendar(pre=pre, post_end=post_end, early_close_post_end=early_close_post_end)
