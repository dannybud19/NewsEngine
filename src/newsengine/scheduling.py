"""Poll cadences per market session and the periodic loop (ARCH 3.1, 6) [O-07, O-20, O-30].

- :class:`Cadence` says how often a job runs in each session (``None`` = not at all, e.g.
  price polling when the market is closed) with an optional New York time window (news polls
  every minute 06:00 to 22:00 ET and every 30 minutes outside it). Due times get 0 to 20%
  jitter from a seeded ``random.Random``, so the same seed gives the same schedule (P6).
- :func:`run_periodic` runs a job on its cadence using :func:`sleep_until` only, so a laptop
  that slept catches up within one 5 s chunk of waking. When the cadence says "not now" it
  sleeps until the next session change instead of spinning.
"""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from newsengine.clock import Clock, sleep_until
from newsengine.logging import get_logger
from newsengine.market.calendar import NY, MarketCalendar
from newsengine.models import Session

log = get_logger(__name__)

_IDLE_RECHECK = timedelta(hours=1)  # when closed and the calendar cannot say when it opens


@dataclass(frozen=True)
class Cadence:
    """Seconds between runs per session; ``None`` means do not run in that session."""

    by_session: Mapping[Session, float | None]
    jitter: float = 0.20
    window: tuple[time, time] | None = None  # New York wall times
    outside_window_s: float | None = None
    name: str = "job"

    # ------------------------------------------------------------ factories
    @classmethod
    def price(cls, regular_s: float = 60.0, extended_s: float = 60.0) -> Cadence:
        """04:00 to 20:00 ET on trading days, nothing when closed [O-20]."""
        return cls(
            {
                Session.PRE: extended_s,
                Session.REGULAR: regular_s,
                Session.POST: extended_s,
                Session.CLOSED: None,
            },
            name="price",
        )

    @classmethod
    def news(
        cls,
        active_s: float,
        quiet_s: float,
        window: tuple[time, time] = (time(6, 0), time(22, 0)),
    ) -> Cadence:
        """News polls in every session (quiet hours affect alerting, never polling)."""
        return cls(
            dict.fromkeys(Session, active_s),
            window=window,
            outside_window_s=quiet_s,
            name="news",
        )

    # ------------------------------------------------------------ queries
    def interval_for(self, session: Session, t: datetime) -> timedelta | None:
        seconds = self.by_session.get(session)
        if seconds is None:
            return None
        if self.window is not None:
            local = t.astimezone(NY).time()
            start, end = self.window
            if not (start <= local < end):
                if self.outside_window_s is None:
                    return None
                seconds = self.outside_window_s
        return timedelta(seconds=seconds)

    def next_due(self, now: datetime, session: Session, rng: random.Random) -> datetime | None:
        interval = self.interval_for(session, now)
        if interval is None:
            return None
        return now + interval * (1.0 + rng.uniform(0.0, self.jitter))


Job = Callable[[], Awaitable[object]]


def _next_change(calendar: MarketCalendar, now: datetime) -> datetime:
    finder = getattr(calendar, "next_session_change", None)
    if finder is None:
        return now + _IDLE_RECHECK
    try:
        return min(finder(now), now + _IDLE_RECHECK)
    except LookupError:
        return now + _IDLE_RECHECK


async def run_periodic(
    clock: Clock,
    job: Job,
    cadence: Cadence,
    calendar: MarketCalendar,
    *,
    rng: random.Random | None = None,
    max_runs: int | None = None,
) -> int:
    """Run ``job`` whenever the cadence allows, forever (or ``max_runs`` times).

    A job that raises is logged and the loop carries on; the supervisor (P8a) handles tasks
    that die outright. Returns the number of runs (only reached with ``max_runs``).
    """
    rng = rng or random.Random(0)
    runs = 0
    while max_runs is None or runs < max_runs:
        now = clock.now()
        session = calendar.session_at(now)
        if cadence.interval_for(session, now) is None:
            await sleep_until(clock, _next_change(calendar, now))
            continue
        try:
            await job()
        except Exception as exc:
            log.warning("job.failed", job=cadence.name, error=type(exc).__name__, detail=str(exc))
        runs += 1
        now = clock.now()
        due = cadence.next_due(now, calendar.session_at(now), rng)
        await sleep_until(clock, due if due is not None else _next_change(calendar, now))
    return runs
