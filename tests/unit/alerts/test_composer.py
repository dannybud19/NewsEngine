"""AlertComposer: numbers from code, labels, deadline then patch (ARCH 11) [O-15, O-38, D-16]."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from newsengine.alerts.composer import NO_CLEAR_NEWS_TEXT, AlertComposer, to_summary_articles
from newsengine.clock import FakeClock
from newsengine.config import SummariserSettings
from newsengine.localdb import LocalDB
from newsengine.models import (
    AlertKind,
    Article,
    Confidence,
    Corroboration,
    Direction,
    ReasonStatus,
    Session,
    Story,
    Tier,
)
from newsengine.store.memory import InMemoryStore
from newsengine.summarise.budget import BudgetGuard
from newsengine.summarise.cache import SummaryCache
from newsengine.summarise.fake import FakeSummariser
from newsengine.summarise.fallback import HeadlineFallbackSummariser
from newsengine.summarise.service import SummaryService, make_breaker
from newsengine.taxonomy import EventType

T0 = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
REF_TIME = datetime(2026, 12, 16, 21, 0, tzinfo=UTC)  # 16 Dec close (NY)


@dataclass
class State:
    price: float = 129.02
    ref_price: float = 136.10
    ref_time: datetime | None = REF_TIME
    move_day: float | None = -5.2
    session: Session = Session.REGULAR
    confidence: Confidence = Confidence.HIGH


@dataclass
class Book:
    states: dict[str, State] = field(default_factory=dict)

    def state(self, ticker: str) -> State | None:
        return self.states.get(ticker)


@dataclass
class Candidate:
    tier: Tier = Tier.INTERRUPT
    priority: int = 5
    kind: AlertKind = AlertKind.NEWS_AND_MOVE
    ticker: str = "NVDA"
    story_id: str | None = "story-1"
    session_day: date = date(2026, 12, 17)
    move_day: float | None = -5.0
    ref_price: float = 136.0
    ref_time: datetime | None = REF_TIME
    move_since_news: float | None = -2.0
    news_ref_price: float | None = 131.0
    news_ref_time: datetime | None = T0 - timedelta(minutes=30)
    ladder_level: int | None = 4
    confidence: Confidence = Confidence.HIGH
    corroboration: Corroboration | None = Corroboration.CONFIRMED
    needs_summary: bool = True
    score: float | None = 61.0


def art(i: int, title: str, *, syndicated_of: str | None = None, minutes_ago: int = 10) -> Article:
    return Article(
        id=f"art{i}",
        canonical_url=f"https://news.example.com/{i}",
        outlet_id=f"outlet{i}.com",
        title=title,
        title_norm=title.lower(),
        one_line=title,
        snippet=f"{title}. More detail.",
        published_at=T0 - timedelta(minutes=minutes_ago),
        seen_at=T0 - timedelta(minutes=minutes_ago),
        syndicated_of=syndicated_of,
    )


def story(articles: list[Article], corroboration: Corroboration = Corroboration.CONFIRMED) -> Story:
    return Story(
        id="story-1",
        ticker="NVDA",
        event_type=EventType.GOV_ACTION,
        first_seen=T0 - timedelta(minutes=30),
        last_seen=T0,
        seed_article_id=articles[0].id,
        headline_article_id=articles[0].id,
        headline=articles[0].title,
        one_line=articles[0].title,
        article_ids=[a.id for a in articles],
        corroboration=corroboration,
    )


def build(
    clock: FakeClock,
    fake: FakeSummariser,
    *,
    state: State | None = None,
    store: InMemoryStore | None = None,
) -> AlertComposer:
    db = LocalDB()
    svc = SummaryService(
        primary=fake,
        fallback=HeadlineFallbackSummariser(clock=clock),
        cache=SummaryCache(db),
        budget=BudgetGuard(db, clock, SummariserSettings()),
        breaker=make_breaker(clock),
        clock=clock,
        deadline_s=8,
    )
    return AlertComposer(
        svc, Book({"NVDA": state or State()}), store, clock, companies={"NVDA": "NVIDIA"}
    )


ARTS = [art(1, "US widens chip export curbs on China"), art(2, "Nvidia hit by new export rules")]


async def test_numbers_from_code(fake_clock: FakeClock) -> None:
    fake = FakeSummariser()
    # the fake echoes a headline holding other numbers; none of them may leak into the numbers
    arts = [art(1, "Nvidia could fall 20% to $99 says one blog")]
    composer = build(fake_clock, fake)
    alert = await composer.compose(Candidate(), story(arts), arts)
    assert (alert.move_pct, alert.price, alert.ref_price) == (-5.2, 129.02, 136.10)
    msg = composer.message(alert)
    assert msg.startswith("NVDA -5.2% (regular, vs 16 Dec close 136.10): ")
    assert alert.direction is Direction.DOWN
    assert alert.reason_status is ReasonStatus.SUMMARISED
    assert alert.news_ref_price == 131.0 and alert.move_since_news_pct == -2.0
    # a ladder row with a story attached keeps the ladder key family (ARCH 4.3 table, P6a)
    assert alert.id.startswith("al_")
    assert alert.dedupe_key == "news_and_move|NVDA|ladder:4|down|arm:0|2026-12-17"
    assert fake.requests[0].company == "NVIDIA"
    assert fake.requests[0].move_pct == -5.2


async def test_deadline_ships_fallback_then_patches(fake_clock: FakeClock) -> None:
    store = InMemoryStore()
    fake = FakeSummariser(delay_s=20, clock=fake_clock)
    composer = build(fake_clock, fake, store=store)
    task = asyncio.ensure_future(composer.compose(Candidate(), story(ARTS), ARTS))
    await fake_clock.run_until(T0 + timedelta(seconds=8))
    assert task.done()
    alert = task.result()
    assert fake_clock.now() == T0 + timedelta(seconds=8)
    assert alert.reason_status is ReasonStatus.UNSUMMARISED
    assert alert.reason == ARTS[0].title  # headline fallback
    assert await store.add_alert(alert)
    assert composer.pending_patches == 1

    late = asyncio.ensure_future(composer.late_patch(alert))
    await fake_clock.run_until(T0 + timedelta(seconds=20))
    patched = await late
    assert patched is not None
    assert patched.reason_status is ReasonStatus.SUMMARISED
    assert patched.updated_at == T0 + timedelta(seconds=20)
    stored = await store.alerts(tiers=[Tier.INTERRUPT])
    assert stored[0].reason_status is ReasonStatus.SUMMARISED
    assert composer.pending_patches == 0
    assert fake.calls == 1


async def test_late_patch_nothing_pending(fake_clock: FakeClock) -> None:
    composer = build(fake_clock, FakeSummariser())
    alert = await composer.compose(Candidate(), story(ARTS), ARTS)
    assert await composer.late_patch(alert) is None
    fb = HeadlineFallbackSummariser().build(composer.build_request(Candidate(), None, ARTS, None))
    assert await composer.patch(alert, fb) is alert  # fallback never overwrites
    assert alert.reason_status is ReasonStatus.SUMMARISED


async def test_price_only_no_claude_call(fake_clock: FakeClock) -> None:
    fake = FakeSummariser()
    composer = build(fake_clock, fake)
    cand = Candidate(
        kind=AlertKind.PRICE_ONLY,
        story_id=None,
        move_since_news=None,
        news_ref_price=None,
        news_ref_time=None,
        corroboration=None,
        needs_summary=False,
    )
    alert = await composer.compose(cand, None, [])
    assert alert.reason == NO_CLEAR_NEWS_TEXT
    assert alert.reason_status is ReasonStatus.UNSUMMARISED
    assert alert.corroboration is None
    assert fake.calls == 0
    assert "unconfirmed" not in composer.message(alert)


async def test_no_summary_needed_uses_headline(fake_clock: FakeClock) -> None:
    fake = FakeSummariser()
    composer = build(fake_clock, fake)
    alert = await composer.compose(Candidate(tier=Tier.DIGEST, needs_summary=False), None, ARTS)
    assert fake.calls == 0
    assert alert.reason == ARTS[0].title
    assert alert.reason_status is ReasonStatus.UNSUMMARISED


async def test_single_source_says_unconfirmed(fake_clock: FakeClock) -> None:
    composer = build(fake_clock, FakeSummariser())
    single = await composer.compose(
        Candidate(corroboration=Corroboration.SINGLE_SOURCE), story(ARTS), ARTS
    )
    assert "unconfirmed" in composer.message(single)
    confirmed = await composer.compose(Candidate(), story(ARTS), ARTS)
    assert "unconfirmed" not in composer.message(confirmed)
    # corroboration falls back to the story's label
    from_story = await composer.compose(
        Candidate(corroboration=None), story(ARTS, Corroboration.SINGLE_SOURCE), ARTS
    )
    assert from_story.unconfirmed


async def test_extended_label(fake_clock: FakeClock) -> None:
    composer = build(fake_clock, FakeSummariser(), state=State(session=Session.POST, move_day=4.4))
    alert = await composer.compose(Candidate(), story(ARTS), ARTS)
    msg = composer.message(alert)
    assert "after-hours (extended)" in msg
    assert msg.startswith("NVDA +4.4%")
    assert alert.extended and alert.confidence is Confidence.LOW
    assert alert.direction is Direction.UP
    pre = build(fake_clock, FakeSummariser(), state=State(session=Session.PRE))
    assert "pre-market (extended)" in pre.message(await pre.compose(Candidate(), None, ARTS))


async def test_without_price_state_uses_candidate(fake_clock: FakeClock) -> None:
    composer = build(fake_clock, FakeSummariser())
    composer.book = None
    alert = await composer.compose(Candidate(), story(ARTS), ARTS)
    assert alert.move_pct == -5.0 and alert.ref_price == 136.0 and alert.price is None


def test_summary_articles_rank_originals_and_cap() -> None:
    arts = [art(i, f"Title {i}", minutes_ago=i) for i in range(1, 11)]
    arts.append(art(20, "Copy of title 5", syndicated_of="art5"))
    picked = to_summary_articles(arts, limit=8)
    assert len(picked) == 8
    assert picked[0].id == "art5" and picked[0].outlets == 2
    assert all(p.id != "art20" for p in picked[:5])


async def test_pending_patch_entries_expire(fake_clock: FakeClock) -> None:
    fake = FakeSummariser(delay_s=20, clock=fake_clock)
    composer = build(fake_clock, fake)
    composer.patch_window_s = 60
    task = asyncio.ensure_future(composer.compose(Candidate(), story(ARTS), ARTS))
    await fake_clock.run_until(T0 + timedelta(seconds=8))
    alert = task.result()
    assert composer.pending_patches == 1
    # nobody calls late_patch: the entry is gone once the patch window has passed
    await fake_clock.run_until(T0 + timedelta(seconds=69))
    assert composer.pending_patches == 0
    assert await composer.late_patch(alert) is None
