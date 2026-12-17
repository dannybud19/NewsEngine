"""Per-story cache and re-summarise rules (ARCH 11, research 07 section 6, O-46)."""

from __future__ import annotations

from datetime import timedelta

from newsengine.clock import FakeClock
from newsengine.config import SummariserSettings
from newsengine.localdb import LocalDB
from newsengine.models import ReasonStatus
from newsengine.summarise.budget import BudgetGuard
from newsengine.summarise.cache import CachedSummariser, SummaryCache
from newsengine.summarise.fake import FakeSummariser
from newsengine.summarise.fallback import HeadlineFallbackSummariser
from newsengine.summarise.service import SummaryService, make_breaker
from tests.unit.summarise.helpers import article, request


def make_service(
    clock: FakeClock, primary: FakeSummariser, db: LocalDB | None = None
) -> SummaryService:
    db = db or LocalDB()
    return SummaryService(
        primary=primary,
        fallback=HeadlineFallbackSummariser(clock=clock),
        cache=SummaryCache(db),
        budget=BudgetGuard(db, clock, SummariserSettings()),
        breaker=make_breaker(clock),
        clock=clock,
        deadline_s=8,
    )


A1 = article(1, "Nvidia wins $2 billion order")
A2 = article(2, "Nvidia order confirmed by buyer")
A3 = article(3, "Analysts react to Nvidia order")
A4 = article(4, "More on the Nvidia order")


async def test_cache_hit_no_second_call(fake_clock: FakeClock) -> None:
    fake = FakeSummariser()
    svc = make_service(fake_clock, fake)
    first = await svc.summarise(request(A1))
    second = await svc.summarise(request(A1))
    assert fake.calls == 1
    assert second == first


async def test_resummarise_rules(fake_clock: FakeClock) -> None:
    fake = FakeSummariser()
    svc = make_service(fake_clock, fake)
    await svc.summarise(request(A1))
    assert fake.calls == 1
    # a new article joins, but only 5 minutes later: reuse
    fake_clock.advance(300)
    await svc.summarise(request(A1, A2))
    assert fake.calls == 1
    # 10 minutes after the last summary: call again
    fake_clock.advance(300)
    await svc.summarise(request(A1, A2))
    assert fake.calls == 2
    # previous result unsummarised -> call again even within 10 minutes
    fake.mode = "overloaded"
    fake_clock.advance(600)
    res = await svc.summarise(request(A1, A2, A3))
    assert res.status is ReasonStatus.UNSUMMARISED
    assert fake.calls == 3  # third call of the day for this story
    fake.mode = "ok"
    fake_clock.advance(60)
    # 4th call in a day for the story is refused by the budget: the last good result is reused
    res = await svc.summarise(request(A1, A2, A3, A4))
    assert fake.calls == 3
    assert res.status is ReasonStatus.SUMMARISED


async def test_cache_survives_restart(fake_clock: FakeClock, tmp_path: object) -> None:
    from pathlib import Path

    path = Path(str(tmp_path)) / "local.sqlite3"
    fake = FakeSummariser()
    await make_service(fake_clock, fake, LocalDB(path)).summarise(request(A1))
    fake2 = FakeSummariser()
    res = await make_service(fake_clock, fake2, LocalDB(path)).summarise(request(A1))
    assert fake2.calls == 0
    assert res.status is ReasonStatus.SUMMARISED


async def test_cached_summariser_never_calls_api(fake_clock: FakeClock) -> None:
    recorded_req = request(A1)
    recorded = await FakeSummariser().summarise(recorded_req)
    replay = CachedSummariser({(recorded_req.story_id, recorded_req.story_version): recorded})
    assert not hasattr(replay, "client")
    assert await replay.summarise(recorded_req) == recorded
    miss = await replay.summarise(request(A1, A2))
    assert miss.status is ReasonStatus.UNSUMMARISED
    assert "replay_miss" in miss.errors
    assert (replay.hits, replay.misses) == (1, 1)


def test_cache_lookup_window() -> None:
    cache = SummaryCache(resummarise_after=timedelta(minutes=10))
    assert cache.latest("nope") is None and cache.last_good("nope") is None
