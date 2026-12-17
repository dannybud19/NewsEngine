"""Budget reservations under concurrency (PR #14 review, blocking item 1) and pruning."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from newsengine.clock import FakeClock
from newsengine.config import SummariserSettings
from newsengine.localdb import LocalDB
from newsengine.models import ReasonStatus
from newsengine.summarise.base import Usage
from newsengine.summarise.budget import BudgetGuard, Reservation
from newsengine.summarise.cache import SummaryCache
from newsengine.summarise.fake import FakeSummariser
from newsengine.summarise.fallback import HeadlineFallbackSummariser
from newsengine.summarise.service import SummaryService, make_breaker
from tests.unit.summarise.helpers import article, request


def make(clock: FakeClock, fake: FakeSummariser, db: LocalDB) -> SummaryService:
    return SummaryService(
        primary=fake,
        fallback=HeadlineFallbackSummariser(clock=clock),
        cache=SummaryCache(db),
        budget=BudgetGuard(db, clock, SummariserSettings()),
        breaker=make_breaker(clock),
        clock=clock,
        deadline_s=8,
    )


async def test_concurrent_calls_cannot_overrun_daily_call_cap(fake_clock: FakeClock) -> None:
    db = LocalDB()
    fake = FakeSummariser(delay_s=2, clock=fake_clock)
    svc = make(fake_clock, fake, db)
    assert svc.budget is not None
    for i in range(29):
        svc.budget.record(Usage(cost_usd=0.001), story_id=f"old{i}")
    reqs = [request(article(i, f"Story {i}"), story_id=f"s{i}") for i in range(10)]
    tasks = [asyncio.ensure_future(svc.summarise(r)) for r in reqs]
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=3))
    results = [t.result() for t in tasks]
    proceeded = [r for r in results if r.status is ReasonStatus.SUMMARISED]
    refused = [r for r in results if "budget:calls_per_day" in r.errors]
    assert len(proceeded) == 1
    assert len(refused) == 9
    assert fake.calls == 1
    assert svc.budget.calls_today() == 30


async def test_concurrent_versions_of_one_story_respect_story_cap(fake_clock: FakeClock) -> None:
    db = LocalDB()
    fake = FakeSummariser(delay_s=2, clock=fake_clock)
    svc = make(fake_clock, fake, db)
    arts = [article(i, f"Story part {i}") for i in range(5)]
    reqs = [request(*arts[: i + 1]) for i in range(5)]  # 5 versions of story-1
    tasks = [asyncio.ensure_future(svc.summarise(r)) for r in reqs]
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=3))
    assert fake.calls == 3
    assert sum("budget:per_story_per_day" in t.result().errors for t in tasks) == 2


def test_reserve_holds_estimate_then_settles_actual(fake_clock: FakeClock) -> None:
    g = BudgetGuard(LocalDB(), fake_clock, SummariserSettings())
    res = g.reserve("s1")
    assert isinstance(res, Reservation)
    assert g.usd_today() == pytest.approx(g.estimate_usd) and g.calls_today() == 1
    assert g.settle(res, Usage(input_tokens=1750, output_tokens=120)) == pytest.approx(0.0047)
    assert g.usd_today() == pytest.approx(0.0047)
    assert g.settle(res, Usage(input_tokens=10**6)) == 0.0  # settles once
    failed = g.reserve("s1")
    assert isinstance(failed, Reservation)
    g.settle(failed, None)  # failed call: slot kept, dollars returned
    assert g.calls_today() == 2 and g.usd_today() == pytest.approx(0.0047)
    unsent = g.reserve("s1")
    assert isinstance(unsent, Reservation)
    g.release(unsent)
    g.release(unsent)
    assert g.calls_today() == 2 and g.story_calls_today("s1") == 2


def test_dollar_estimate_blocks_concurrent_overrun(fake_clock: FakeClock) -> None:
    cfg = SummariserSettings(daily_budget_usd=0.02, max_calls_per_day=1000)
    g = BudgetGuard(LocalDB(), fake_clock, cfg)
    held = [g.reserve(f"s{i}") for i in range(10)]
    ok = [r for r in held if isinstance(r, Reservation)]
    assert len(ok) == int(0.02 // g.estimate_usd) + (0.02 % g.estimate_usd > 0)
    assert "usd_per_day" in held


async def test_call_counts_on_the_day_it_starts() -> None:
    start = datetime(2026, 12, 17, 23, 59, 58, tzinfo=UTC)
    clock = FakeClock(start)
    db = LocalDB()
    fake = FakeSummariser(delay_s=5, clock=clock)
    svc = make(clock, fake, db)
    task = asyncio.ensure_future(svc.summarise(request(article(1, "Late night news"))))
    await clock.run_until(start + timedelta(seconds=6))
    assert task.result().status is ReasonStatus.SUMMARISED
    assert svc.budget is not None
    assert svc.budget.calls_today() == 0  # now 18 Dec
    yesterday = BudgetGuard(db, FakeClock(start), SummariserSettings())
    assert yesterday.calls_today() == 1
    assert yesterday.usd_today() == pytest.approx(0.0047)


def test_budget_prunes_old_day_keys(fake_clock: FakeClock) -> None:
    db = LocalDB()
    old_clock = FakeClock(fake_clock.now() - timedelta(days=70))
    old = BudgetGuard(db, old_clock, SummariserSettings())
    old.record(Usage(cost_usd=0.01), story_id="ancient")
    recent = BudgetGuard(db, FakeClock(fake_clock.now() - timedelta(days=3)), SummariserSettings())
    recent.record(Usage(cost_usd=0.01), story_id="recent")
    keys = lambda: {k for (k,) in db.fetch_sync("SELECT k FROM kv")}  # noqa: E731
    assert len(keys()) == 8
    g = BudgetGuard(db, fake_clock, SummariserSettings())
    assert isinstance(g.reserve("today"), Reservation)  # first reserve of the day prunes
    left = keys()
    assert not any("ancient" in k or "2026-10" in k for k in left)  # day and month keys
    assert any("recent" in k for k in left)
    assert "summariser:budget:usd_month:2026-12" in left


async def test_cache_prunes_old_entries(fake_clock: FakeClock) -> None:
    db = LocalDB()
    cache = SummaryCache(db)
    res = await FakeSummariser().summarise(request(article(1, "x")))
    cache.put("old", "v1", res, fake_clock.now() - timedelta(days=40))
    cache.put("new", "v1", res, fake_clock.now() - timedelta(days=1))  # a new day: prunes
    assert cache.get("old", "v1") is None and cache.latest("old") is None
    assert cache.get("new", "v1") is not None
    reopened = SummaryCache(db)
    assert reopened.get("old", "v1") is None and reopened.get("new", "v1") is not None
    assert cache.prune(fake_clock.now() + timedelta(days=40)) == 2  # exact + latest of "new"
    assert SummaryCache(db).latest("new") is None
