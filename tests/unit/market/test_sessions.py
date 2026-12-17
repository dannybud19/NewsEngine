"""Session boundaries and the UK/US DST mismatch (ARCH 5) [D-16, O-10]."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from newsengine.market.calendar import NY, StaticCalendar
from newsengine.market.sessions import is_extended, is_polling_session, session_at
from newsengine.models import Session

UK = ZoneInfo("Europe/London")


@pytest.fixture
def cal() -> StaticCalendar:
    return StaticCalendar()


@pytest.mark.parametrize(
    ("hh", "mm", "expected"),
    [
        (3, 59, Session.CLOSED),
        (4, 0, Session.PRE),
        (9, 29, Session.PRE),
        (9, 30, Session.REGULAR),
        (15, 59, Session.REGULAR),
        (16, 0, Session.POST),
        (19, 59, Session.POST),
        (20, 0, Session.CLOSED),
    ],
)
def test_session_boundaries(cal: StaticCalendar, hh: int, mm: int, expected: Session) -> None:
    assert session_at(cal, datetime(2026, 12, 17, hh, mm, tzinfo=NY)) is expected


def _open_uk(cal: StaticCalendar, d: date) -> tuple[int, int]:
    hours = cal.regular_hours(d)
    assert hours is not None
    local = hours[0].astimezone(UK)
    return local.hour, local.minute


def test_dst_mismatch_march_2027(cal: StaticCalendar) -> None:
    assert _open_uk(cal, date(2027, 3, 15)) == (13, 30)
    assert _open_uk(cal, date(2027, 3, 29)) == (14, 30)


def test_dst_mismatch_autumn_2027(cal: StaticCalendar) -> None:
    assert _open_uk(cal, date(2027, 11, 1)) == (13, 30)
    assert _open_uk(cal, date(2027, 11, 8)) == (14, 30)


def test_us_switch_sunday_and_monday_after(cal: StaticCalendar) -> None:
    assert session_at(cal, datetime(2027, 3, 14, 10, 0, tzinfo=NY)) is Session.CLOSED
    assert session_at(cal, datetime(2027, 3, 15, 9, 30, tzinfo=NY)) is Session.REGULAR


def test_is_extended() -> None:
    assert is_extended(Session.PRE) and is_extended(Session.POST)
    assert not is_extended(Session.REGULAR) and not is_extended(Session.CLOSED)
    assert is_polling_session(Session.PRE) and not is_polling_session(Session.CLOSED)
