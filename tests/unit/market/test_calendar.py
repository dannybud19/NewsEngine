"""NYSE calendar: holidays, early closes, reference close (ARCH 5) [O-10]."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from newsengine.market.calendar import NY, PandasMarketCalendar, StaticCalendar, ny_datetime
from newsengine.models import Session


@pytest.fixture
def cal() -> StaticCalendar:
    return StaticCalendar()


def test_christmas_eve_2026_early_close(cal: StaticCalendar) -> None:
    d = date(2026, 12, 24)
    assert cal.regular_hours(d) == (
        datetime(2026, 12, 24, 14, 30, tzinfo=UTC),
        datetime(2026, 12, 24, 18, 0, tzinfo=UTC),
    )
    ext = cal.extended_hours(d)
    assert ext is not None
    assert ext[1].astimezone(NY).hour == 17
    assert cal.session_at(ny_datetime(d, time(13, 30))) is Session.POST
    # a pre-market minute on an early-close day (research 06)
    assert cal.session_at(ny_datetime(d, time(4, 1))) is Session.PRE
    assert cal.session_at(ny_datetime(d, time(17, 0))) is Session.CLOSED


def test_christmas_2026_closed(cal: StaticCalendar) -> None:
    d = date(2026, 12, 25)
    assert cal.is_trading_day(d) is False
    assert cal.regular_hours(d) is None and cal.extended_hours(d) is None
    t = datetime(2026, 12, 25, 0, 0, tzinfo=NY)
    for _ in range(24 * 4):
        assert cal.session_at(t) is Session.CLOSED
        t += timedelta(minutes=15)


def test_weekend_closed(cal: StaticCalendar) -> None:
    sat = datetime(2026, 12, 19, 12, 0, tzinfo=NY)
    assert cal.is_trading_day(sat.date()) is False
    assert cal.session_at(sat) is Session.CLOSED


def test_previous_regular_close_over_holiday(cal: StaticCalendar) -> None:
    t = datetime(2026, 12, 28, 5, 0, tzinfo=NY)
    assert cal.previous_regular_close(t) == datetime(2026, 12, 24, 13, 0, tzinfo=NY)


def test_previous_regular_close_same_day_after_close(cal: StaticCalendar) -> None:
    t = datetime(2026, 12, 17, 16, 30, tzinfo=NY)
    assert cal.previous_regular_close(t) == datetime(2026, 12, 17, 16, 0, tzinfo=NY)
    during = datetime(2026, 12, 17, 10, 0, tzinfo=NY)
    assert cal.previous_regular_close(during) == datetime(2026, 12, 16, 16, 0, tzinfo=NY)


def test_session_day_boundary_at_4am(cal: StaticCalendar) -> None:
    assert cal.session_day(datetime(2026, 12, 18, 3, 59, tzinfo=NY)) == date(2026, 12, 17)
    assert cal.session_day(datetime(2026, 12, 18, 4, 0, tzinfo=NY)) == date(2026, 12, 18)


def test_next_session_change(cal: StaticCalendar) -> None:
    fri_night = datetime(2026, 12, 18, 21, 0, tzinfo=NY)
    assert cal.next_session_change(fri_night) == datetime(2026, 12, 21, 4, 0, tzinfo=NY)
    morning = datetime(2026, 12, 21, 5, 0, tzinfo=NY)
    assert cal.next_session_change(morning) == datetime(2026, 12, 21, 9, 30, tzinfo=NY)


def test_naive_datetime_rejected(cal: StaticCalendar) -> None:
    with pytest.raises(ValueError):
        cal.session_at(datetime(2026, 12, 17, 12, 0))  # noqa: DTZ001


def _pandas_or_skip(start: date) -> PandasMarketCalendar:
    try:
        return PandasMarketCalendar(start)
    except ImportError:  # pragma: no cover
        pytest.skip("pandas_market_calendars not importable")


def test_static_and_pandas_agree_2026_2027() -> None:
    static = StaticCalendar()
    pandas_cal = _pandas_or_skip(date(2026, 1, 1))
    d = date(2026, 1, 1)
    while d <= date(2027, 12, 31):
        assert static.regular_hours(d) == pandas_cal.regular_hours(d), d
        d += timedelta(days=1)


def test_pandas_loads_outside_precomputed_range() -> None:
    pandas_cal = _pandas_or_skip(date(2026, 12, 1))
    assert pandas_cal.is_trading_day(date(2028, 7, 4)) is False
    assert pandas_cal.is_trading_day(date(2028, 7, 5)) is True
