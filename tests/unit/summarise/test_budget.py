"""Spend guard [O-03, O-28]: calls/day, $/day, $/month, per story/day; persisted."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from newsengine.clock import FakeClock
from newsengine.config import SummariserSettings
from newsengine.localdb import LocalDB
from newsengine.summarise.base import Usage
from newsengine.summarise.budget import BudgetGuard, cost_usd

TYPICAL = Usage(input_tokens=1750, output_tokens=120)  # ~$0.0047 at $2/$10 per MTok


def guard(clock: FakeClock, db: LocalDB | None = None, **cfg: float) -> BudgetGuard:
    return BudgetGuard(db or LocalDB(), clock, SummariserSettings(**cfg))  # type: ignore[arg-type]


def test_thirty_calls_per_day_cap(fake_clock: FakeClock) -> None:
    g = guard(fake_clock)
    for i in range(30):
        assert g.allow(f"s{i}") is True
        g.record(TYPICAL, story_id=f"s{i}")
    assert g.allow("s31") == "calls_per_day"
    assert g.calls_today() == 30


def test_dollar_caps(fake_clock: FakeClock) -> None:
    g = guard(fake_clock, max_calls_per_day=1000)
    assert cost_usd(1750, 120, {"input": 2.0, "output": 10.0}) == pytest.approx(0.0047)
    big = Usage(input_tokens=100_000, output_tokens=10_000)  # $0.30
    g.record(big)
    assert g.allow() is True
    g.record(big)  # $0.60 today
    assert g.usd_today() == pytest.approx(0.60)
    assert g.allow() == "usd_per_day"
    # the next UTC day starts a fresh daily count
    fake_clock.advance(86_400)
    assert g.allow() is True


def test_month_cap_alone(fake_clock: FakeClock) -> None:
    g = guard(fake_clock, max_calls_per_day=1000, daily_budget_usd=100.0)
    g.record(Usage(input_tokens=4_000_000))  # $8.00
    assert g.allow() == "usd_per_month"
    fake_clock.advance(86_400)
    assert g.allow() == "usd_per_month"  # still December
    # 00:00 UTC on the 1st resets the month, like Anthropic's own cap
    g2 = guard(FakeClock(datetime(2027, 1, 1, 0, 1, tzinfo=UTC)), g._db)
    assert g2.allow() is True


def test_three_per_story_per_day(fake_clock: FakeClock) -> None:
    g = guard(fake_clock)
    for _ in range(3):
        assert g.allow("story-1") is True
        g.record(TYPICAL, story_id="story-1")
    assert g.allow("story-1") == "per_story_per_day"
    assert g.allow("story-2") is True
    fake_clock.advance(86_400)
    assert g.allow("story-1") is True


def test_counters_survive_restart(fake_clock: FakeClock, tmp_path: object) -> None:
    from pathlib import Path

    path = Path(str(tmp_path)) / "local.sqlite3"
    db = LocalDB(path)
    g = guard(fake_clock, db)
    for _ in range(3):
        g.record(TYPICAL, story_id="story-1")
    db.close()
    g2 = guard(fake_clock, LocalDB(path))
    assert g2.calls_today() == 3
    assert g2.usd_today() == pytest.approx(3 * 0.0047)
    assert g2.allow("story-1") == "per_story_per_day"


def test_usage_without_tokens_uses_its_own_cost(fake_clock: FakeClock) -> None:
    g = guard(fake_clock)
    assert g.record(Usage(cost_usd=0.01)) == pytest.approx(0.01)
    assert g.record(None) == 0.0
    assert g.calls_today() == 2
