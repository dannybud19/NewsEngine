"""The interrupt window: UK work hours, whatever the US session (ARCH 5) [D-17, O-47].

Inside the window (default Mon-Fri 09:00-18:00 Europe/London) an alert may interrupt; outside
it (``is_quiet(t) is True``) items go to the digest, delivered when the next window starts
(``work_start_crossed``) and on wake. London DST is handled by ``zoneinfo``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from newsengine.config import QuietHoursSettings


def _hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _require_aware(t: datetime) -> None:
    if t.tzinfo is None or t.utcoffset() is None:
        raise ValueError(f"naive datetime not allowed: {t!r}")


class QuietHours:
    def __init__(self, cfg: QuietHoursSettings | None = None) -> None:
        cfg = cfg or QuietHoursSettings()
        self.tz = ZoneInfo(cfg.tz)
        self.work_days = frozenset(cfg.work_days)  # ISO weekdays, Mon=1
        self.start = _hhmm(cfg.start)
        self.end = _hhmm(cfg.end)
        if self.end <= self.start:
            raise ValueError("quiet_hours.end must be after quiet_hours.start")

    def _is_work_day(self, d: date) -> bool:
        return d.isoweekday() in self.work_days

    def is_quiet(self, t: datetime) -> bool:
        """True outside the interrupt window."""
        _require_aware(t)
        local = t.astimezone(self.tz)
        if not self._is_work_day(local.date()):
            return True
        return not (self.start <= local.time() < self.end)

    def window_start(self, d: date) -> datetime:
        """Start of the work window on local date ``d``, as UTC."""
        return datetime.combine(d, self.start, tzinfo=self.tz).astimezone(UTC)

    def work_start_crossed(self, prev: datetime, now: datetime) -> bool:
        """True if a work-window start lies in ``(prev, now]`` (the digest delivery trigger).

        Called with consecutive ticks, each start is reported exactly once. A long gap (laptop
        asleep over several starts) reports True once for the whole gap.
        """
        _require_aware(prev)
        _require_aware(now)
        if now <= prev:
            return False
        day = prev.astimezone(self.tz).date()
        last = now.astimezone(self.tz).date()
        while day <= last:
            if self._is_work_day(day) and prev < self.window_start(day) <= now:
                return True
            day += timedelta(days=1)
        return False

    def next_work_start(self, t: datetime) -> datetime:
        """The first work-window start strictly after ``t``."""
        _require_aware(t)
        day = t.astimezone(self.tz).date()
        for _ in range(15):
            if self._is_work_day(day) and self.window_start(day) > t:
                return self.window_start(day)
            day += timedelta(days=1)
        raise LookupError("no work day configured")
