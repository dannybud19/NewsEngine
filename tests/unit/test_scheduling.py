"""Cadences per session and run_periodic on the FakeClock (ARCH 3.1) [O-07, O-20, O-30]."""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, time, timedelta

from newsengine.clock import FakeClock
from newsengine.market.calendar import NY, StaticCalendar
from newsengine.models import Session
from newsengine.scheduling import Cadence, run_periodic

CAL = StaticCalendar()


def test_no_polls_when_closed() -> None:
    cadence = Cadence.price()
    rng = random.Random(1)
    t = datetime(2026, 12, 25, 0, 0, tzinfo=NY)
    for _ in range(48):
        session = CAL.session_at(t)
        assert session is Session.CLOSED
        assert cadence.interval_for(session, t) is None
        assert cadence.next_due(t, session, rng) is None
        t += timedelta(minutes=30)


def test_price_cadence_in_session() -> None:
    cadence = Cadence.price(regular_s=60, extended_s=120)
    t = datetime(2026, 12, 17, 10, 0, tzinfo=NY)
    assert cadence.interval_for(Session.REGULAR, t) == timedelta(seconds=60)
    assert cadence.interval_for(Session.PRE, t) == timedelta(seconds=120)
    due = cadence.next_due(t, Session.REGULAR, random.Random(1))
    assert due is not None and timedelta(seconds=60) <= due - t <= timedelta(seconds=72)


def test_news_cadence_window() -> None:
    cadence = Cadence.news(active_s=60, quiet_s=1800, window=(time(6, 0), time(22, 0)))
    day = datetime(2026, 12, 17, 12, 0, tzinfo=NY)
    night = datetime(2026, 12, 17, 23, 0, tzinfo=NY)
    assert cadence.interval_for(Session.REGULAR, day) == timedelta(seconds=60)
    assert cadence.interval_for(Session.CLOSED, night) == timedelta(seconds=1800)
    no_outside = Cadence({Session.CLOSED: 60}, window=(time(6), time(22)))
    assert no_outside.interval_for(Session.CLOSED, night) is None


def test_jitter_deterministic_with_seed() -> None:
    cadence = Cadence.price()
    t0 = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)

    def sequence(seed: int) -> list[datetime]:
        rng = random.Random(seed)
        out, t = [], t0
        for _ in range(20):
            nxt = cadence.next_due(t, Session.REGULAR, rng)
            assert nxt is not None
            out.append(nxt)
            t = nxt
        return out

    assert sequence(17) == sequence(17)
    assert sequence(17) != sequence(18)
    gaps = [
        (b - a).total_seconds() for a, b in zip([t0, *sequence(17)], sequence(17), strict=False)
    ]
    assert all(60 <= g <= 72 for g in gaps)


async def test_run_periodic_runs_on_cadence_and_sleeps_through_close() -> None:
    # Thu 24 Dec 2026 16:58 ET: post-market until 17:00 (early close), then closed until Mon
    clock = FakeClock(datetime(2026, 12, 24, 16, 58, tzinfo=NY))
    runs: list[datetime] = []

    async def job() -> None:
        runs.append(clock.now())

    task = asyncio.ensure_future(
        run_periodic(clock, job, Cadence.price(), CAL, rng=random.Random(3), max_runs=4)
    )
    # Only one task and a synchronous callback body. One idle yield per 5 s chunk suffices.
    await clock.run_until(datetime(2026, 12, 28, 4, 10, tzinfo=NY), quiet_rounds=1)
    assert task.result() == 4
    ny = [r.astimezone(NY) for r in runs]
    assert ny[0] == datetime(2026, 12, 24, 16, 58, tzinfo=NY)
    assert ny[1].date().day == 24 and ny[1].hour == 16
    assert ny[2] == datetime(2026, 12, 28, 4, 0, tzinfo=NY)  # nothing over the holiday
    assert ny[3] - ny[2] >= timedelta(seconds=60)


async def test_run_periodic_survives_failing_job() -> None:
    clock = FakeClock(datetime(2026, 12, 17, 10, 0, tzinfo=NY))
    calls = 0

    async def job() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("boom")

    task = asyncio.ensure_future(run_periodic(clock, job, Cadence.price(), CAL, max_runs=3))
    await clock.run_until(clock.now() + timedelta(minutes=10))
    assert task.result() == 3 and calls == 3
