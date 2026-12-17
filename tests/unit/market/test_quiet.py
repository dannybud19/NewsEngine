"""The O-47 interrupt window: UK work hours regardless of the US session [D-17]."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from newsengine.config import QuietHoursSettings
from newsengine.market.calendar import StaticCalendar
from newsengine.market.quiet import QuietHours
from newsengine.models import Session

UK = ZoneInfo("Europe/London")


@pytest.fixture
def qh() -> QuietHours:
    return QuietHours(QuietHoursSettings())


def test_default_work_hours(qh: QuietHours) -> None:
    assert qh.is_quiet(datetime(2026, 12, 17, 10, 0, tzinfo=UK)) is False
    assert qh.is_quiet(datetime(2026, 12, 17, 21, 0, tzinfo=UK)) is True
    assert qh.is_quiet(datetime(2026, 12, 19, 12, 0, tzinfo=UK)) is True  # Saturday
    assert qh.is_quiet(datetime(2026, 12, 17, 9, 0, tzinfo=UK)) is False
    assert qh.is_quiet(datetime(2026, 12, 17, 18, 0, tzinfo=UK)) is True


def _count_crossings(qh: QuietHours, start: datetime, minutes: int) -> list[datetime]:
    hits = []
    prev = start.astimezone(UTC)  # step in UTC: wall-time arithmetic is wrong across DST
    for _ in range(minutes):
        now = prev + timedelta(minutes=1)
        if qh.work_start_crossed(prev, now):
            hits.append(now)
        prev = now
    return hits


def test_work_start_crossed_once(qh: QuietHours) -> None:
    hits = _count_crossings(qh, datetime(2026, 12, 17, 7, 0, tzinfo=UK), 4 * 60)
    assert hits == [datetime(2026, 12, 17, 9, 0, tzinfo=UK)]
    # DST Sunday 28 Mar 2027 (UK clocks go forward): Sat 00:00 to Mon 12:00 -> Monday 09:00 BST
    hits = _count_crossings(qh, datetime(2027, 3, 27, 0, 0, tzinfo=UK), 60 * 60)
    assert len(hits) == 1
    assert hits[0] == datetime(2027, 3, 29, 9, 0, tzinfo=UK)
    # a long gap over several starts reports once; a backwards or empty range never
    assert qh.work_start_crossed(
        datetime(2026, 12, 14, 8, 0, tzinfo=UK), datetime(2026, 12, 18, 10, 0, tzinfo=UK)
    )
    t = datetime(2026, 12, 17, 9, 0, tzinfo=UK)
    assert not qh.work_start_crossed(t, t)


def test_dst_sunday_with_sunday_work_day() -> None:
    qh = QuietHours(QuietHoursSettings(work_days=[7], start="01:30", end="03:00"))
    # 28 Mar 2027 01:30 London does not exist (01:00 -> 02:00); zoneinfo maps it to 02:30 BST
    start = datetime(2027, 3, 28, 0, 0, tzinfo=UK)
    assert len(_count_crossings(qh, start, 4 * 60)) == 1


def test_window_ignores_us_session(qh: QuietHours) -> None:
    cal = StaticCalendar()
    at_1500 = datetime(2026, 12, 17, 15, 0, tzinfo=UK)
    at_1900 = datetime(2026, 12, 17, 19, 0, tzinfo=UK)
    at_0830 = datetime(2026, 12, 17, 8, 30, tzinfo=UK)
    assert cal.session_at(at_1500) is Session.REGULAR and not qh.is_quiet(at_1500)
    assert cal.session_at(at_1900) is Session.REGULAR and qh.is_quiet(at_1900)
    # In December 08:30 UK is 03:30 ET (before pre-market); it is quiet either way.
    assert cal.session_at(at_0830) is Session.CLOSED and qh.is_quiet(at_0830)
    # In the March mismatch week 08:30 UK is 04:30 ET, US pre-market: still quiet [O-47]
    mismatch = datetime(2027, 3, 15, 8, 30, tzinfo=UK)
    assert cal.session_at(mismatch) is Session.PRE and qh.is_quiet(mismatch)
    # and 09:30 UK that day (pre-market) is inside the window, so not quiet
    inside = datetime(2027, 3, 15, 9, 30, tzinfo=UK)
    assert cal.session_at(inside) is Session.PRE and not qh.is_quiet(inside)


def test_next_work_start(qh: QuietHours) -> None:
    fri_evening = datetime(2026, 12, 18, 19, 0, tzinfo=UK)
    assert qh.next_work_start(fri_evening) == datetime(2026, 12, 21, 9, 0, tzinfo=UK)


def test_bad_window_rejected() -> None:
    with pytest.raises(ValueError):
        QuietHours(QuietHoursSettings(start="18:00", end="09:00"))
