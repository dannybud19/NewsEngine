"""Digest builder: items from stored Alert rows, order, delivery timing (BUILD_PLAN P6b)
[D-10, O-01, O-16, O-32, O-38, O-41, O-47]."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from newsengine.digest.builder import DigestBuilder, headline_items
from newsengine.market.quiet import QuietHours
from newsengine.models import AlertKind, Corroboration, DigestReason, SourceRef, Story, Tier
from newsengine.scoring.candidates import AlertCandidate
from newsengine.scoring.gates import DIGEST_DELIVERED, AlertGates
from newsengine.store.memory import InMemoryStore
from newsengine.taxonomy import EventType
from tests.fakes.prices import et
from tests.fakes.scenarios import bare_gates, cand, settings, uk
from tests.fakes.stories import story

E = EventType
CFG = settings()
QUIET = QuietHours(CFG.quiet_hours)
NIGHT = uk(2026, 12, 17, 21, 30)  # outside the work window
M = timedelta(minutes=1)


def news_cand(
    s: Story,
    at: datetime,
    *,
    tier: Tier,
    score: float,
    move: float = 0.5,
    kind: AlertKind = AlertKind.NEWS_AND_MOVE,
) -> AlertCandidate:
    return cand(
        s.ticker,
        at=at,
        move=move,
        tier=tier,
        kind=kind,
        origin="news",
        level=None,
        story_id=s.id,
        priority=1 if tier is Tier.INTERRUPT else 3,
        corroboration=s.corroboration,
        event_type=s.event_type.value,
    ).with_(score=score)


def with_source(s: Story) -> Story:
    s.sources = [SourceRef(url=f"https://www.reuters.com/{s.id}", headline=s.headline)]
    return s


class Setup:
    def __init__(self) -> None:
        self.store = InMemoryStore()
        self.gates: AlertGates = bare_gates(CFG)
        self.builder = DigestBuilder(self.store, QUIET, CFG, gates=self.gates)

    async def add(self, c: AlertCandidate, at: datetime) -> None:
        res = await self.gates.submit(c, at, self.store)
        assert res.action in ("new", "update"), res.trace

    async def stories(self, *ss: Story) -> None:
        for s in ss:
            await self.store.upsert_story(with_source(s))


async def test_digest_built_from_alert_rows() -> None:
    st = Setup()
    earn = story(E.EARNINGS, ticker="MSFT", story_id="earn", primary=True, first_seen=NIGHT)
    legal = story(E.MAJOR_LEGAL, ticker="GOOGL", story_id="doj", first_seen=NIGHT)
    ambient = story(E.PRODUCT, story_id="amb", first_seen=NIGHT)  # no Alert row
    await st.stories(earn, legal, ambient)
    await st.add(news_cand(earn, NIGHT, tier=Tier.INTERRUPT, score=74, move=2.0), NIGHT)
    await st.add(news_cand(legal, NIGHT + M, tier=Tier.DIGEST, score=56), NIGHT + M)
    stored = await st.store.alerts(tiers=[Tier.DIGEST_PRIORITY, Tier.DIGEST])
    assert {a.tier for a in stored} == {Tier.DIGEST_PRIORITY, Tier.DIGEST}

    work = uk(2026, 12, 18, 9, 0)
    d = await st.builder.build("work_start", NIGHT - timedelta(hours=1), work, work)
    assert [i.story_id for i in d.items] == ["earn", "doj"]
    assert "amb" not in {i.story_id for i in d.items}
    assert d.reason is DigestReason.WORK_START
    assert set(d.alert_ids) == {a.id for a in stored}
    assert d.tickers == ["GOOGL", "MSFT"]
    assert await st.store.latest_digest() == d
    # rows are stamped and never delivered twice
    again = await st.store.alerts(tiers=[Tier.DIGEST_PRIORITY, Tier.DIGEST])
    assert all(DIGEST_DELIVERED in a.delivered for a in again)
    d2 = await st.builder.build("wake", NIGHT - timedelta(hours=1), work + M, work + M)
    assert d2.items == []
    # stories were marked digested in the gates [O-41]
    assert st.gates.stories["earn"].digested_at == work


async def test_digest_order() -> None:
    st = Setup()
    t = NIGHT
    earn = story(E.EARNINGS, ticker="MSFT", story_id="earn", primary=True, first_seen=t)
    crit = story(E.GOV_ACTION, story_id="ban", primary=True, first_seen=t)
    d_hi = story(E.MAJOR_LEGAL, ticker="GOOGL", story_id="hi", first_seen=t)
    d_lo = story(E.ANALYST, ticker="AMZN", story_id="lo", first_seen=t)
    d_earn = story(E.EARNINGS, ticker="AAPL", story_id="aearn", confidence=0.36, first_seen=t)
    await st.stories(earn, crit, d_hi, d_lo, d_earn)
    # deferred interrupts become DIGEST_PRIORITY rows; the critical one has the higher score
    await st.add(news_cand(crit, t, tier=Tier.INTERRUPT, score=80), t)
    await st.add(news_cand(earn, t + M, tier=Tier.INTERRUPT, score=74), t + M)
    await st.add(news_cand(d_lo, t + 2 * M, tier=Tier.DIGEST, score=31), t + 2 * M)
    await st.add(news_cand(d_earn, t + 3 * M, tier=Tier.DIGEST, score=20), t + 3 * M)
    await st.add(news_cand(d_hi, t + 4 * M, tier=Tier.DIGEST, score=58), t + 4 * M)
    # a price-only 2.6% DIGEST row (no score) goes after the scored DIGEST rows
    price = cand("NVDA", at=t + 5 * M, move=2.6, tier=Tier.DIGEST, level=0, priority=3)
    await st.add(price, t + 5 * M)
    work = uk(2026, 12, 18, 9, 0)
    d = await st.builder.build("work_start", t - M, work, work)
    order = [i.story_id or i.ticker for i in d.items]
    # earnings on top of the whole digest [O-01], then DIGEST_PRIORITY, then DIGEST by score
    assert order == ["earn", "aearn", "ban", "hi", "lo", "NVDA"]
    assert [i.tier for i in d.items[:3]] == [
        Tier.DIGEST_PRIORITY,
        Tier.DIGEST,
        Tier.DIGEST_PRIORITY,
    ]
    assert [i.story_id for i in headline_items(d, n=3)] == ["earn", "aearn", "ban"]
    assert d.items[-1].headline.startswith("NVDA +2.6%")


async def test_one_item_per_story_and_pushed_stories_left_out() -> None:
    st = Setup()
    s = story(E.MAJOR_LEGAL, story_id="s", first_seen=NIGHT)
    pushed = story(E.GUIDANCE, ticker="AAPL", story_id="p", primary=True)
    await st.stories(s, pushed)
    await st.add(news_cand(s, NIGHT, tier=Tier.DIGEST, score=56), NIGHT)
    await st.add(news_cand(s, NIGHT + M, tier=Tier.INTERRUPT, score=60, move=2.0), NIGHT + M)
    day = et(2026, 12, 17, 10, 0)  # inside the window: a real push
    await st.add(news_cand(pushed, day, tier=Tier.DIGEST, score=50), day)
    await st.add(news_cand(pushed, day + M, tier=Tier.INTERRUPT, score=70), day + M)
    work = uk(2026, 12, 18, 9, 0)
    d = await st.builder.build("work_start", day - M, work, work)
    assert [(i.story_id, i.tier) for i in d.items] == [("s", Tier.DIGEST_PRIORITY)]


async def test_due_at_work_start() -> None:
    b = DigestBuilder(InMemoryStore(), QUIET, CFG)
    last = uk(2026, 12, 17, 9, 0)
    first_tick = uk(2026, 12, 18, 9, 0, 5)
    assert b.due(first_tick, last, deferred_count=3) == "work_start"
    assert b.due(first_tick, last, deferred_count=0) is None
    assert b.due(uk(2026, 12, 18, 9, 1), first_tick, deferred_count=3) is None  # delivered
    assert b.due(uk(2026, 12, 18, 7, 0), last, deferred_count=3) is None  # still quiet
    assert b.due(uk(2026, 12, 19, 9, 0, 5), last, deferred_count=3) is None  # Saturday
    assert b.due(uk(2026, 12, 21, 9, 0, 5), last, deferred_count=3) == "work_start"  # Monday


async def test_due_on_wake_and_restart() -> None:
    b = DigestBuilder(InMemoryStore(), QUIET, CFG)
    last = uk(2026, 12, 18, 9, 0)
    t = uk(2026, 12, 18, 23, 0)  # quiet hours: wake still delivers [D-10]
    assert b.due(t, last, 2, woke=True) == "wake"
    assert b.due(t, last, 2, restarted=True) == "restart"
    assert b.due(t, last, 0, woke=True) is None
    assert b.due(t, last, 0, restarted=True) is None


async def test_pending_count_counts_deferred_and_backfill() -> None:
    st = Setup()
    s = story(E.MAJOR_LEGAL, story_id="s", first_seen=NIGHT)
    b = story(E.MAJOR_LEGAL, ticker="AAPL", story_id="b", first_seen=NIGHT)
    day = story(E.MAJOR_LEGAL, ticker="MSFT", story_id="d")
    await st.stories(s, b, day)
    await st.add(news_cand(s, NIGHT, tier=Tier.INTERRUPT, score=60, move=2.0), NIGHT)
    await st.add(news_cand(b, NIGHT, tier=Tier.DIGEST, score=40).with_(is_backfill=True), NIGHT)
    noon = et(2026, 12, 17, 7, 0)
    await st.add(news_cand(day, noon, tier=Tier.DIGEST, score=40), noon)  # neither
    n = await st.builder.pending_count(None, uk(2026, 12, 18, 9, 0))
    assert n == 2


async def test_digest_links_present() -> None:
    st = Setup()
    stories = [
        story(
            E.MAJOR_LEGAL,
            ticker=tk,
            story_id=f"s{i}",
            outlets=("reuters", "bloomberg"),
            first_seen=NIGHT,
        )
        for i, tk in enumerate(("NVDA", "AAPL", "MSFT"))
    ]
    await st.stories(*stories)
    for i, s in enumerate(stories):
        await st.add(news_cand(s, NIGHT + i * M, tier=Tier.DIGEST, score=50), NIGHT + i * M)
    rumour = story(E.TAKEOVER_TARGET, ticker="AMZN", story_id="r", outlets=("unknown.example",))
    assert rumour.corroboration is Corroboration.SINGLE_SOURCE
    await st.stories(rumour)
    await st.add(news_cand(rumour, NIGHT + 5 * M, tier=Tier.DIGEST, score=45), NIGHT + 5 * M)
    work = uk(2026, 12, 18, 9, 0)
    d = await st.builder.build("work_start", NIGHT - M, work, work)
    assert len(d.items) == 4
    for it in d.items:
        assert it.url and it.url.startswith("https://")
        assert it.headline and it.one_line
    flagged = {i.story_id: i.unconfirmed for i in d.items}
    assert flagged["r"] is True and flagged["s0"] is False
    lines = DigestBuilder.as_lines(d)
    assert any("(unconfirmed)" in line for line in lines)


async def test_price_only_items_have_headline_and_line() -> None:
    st = Setup()
    t = NIGHT
    await st.add(cand("NVDA", at=t, move=2.7, tier=Tier.DIGEST, level=0, priority=3), t)
    work = uk(2026, 12, 18, 9, 0)
    d = await st.builder.build("work_start", t - M, work, work)
    (it,) = d.items
    assert it.headline == "NVDA +2.7% (regular)"
    assert it.one_line == "No clear news yet."
    assert it.url is None  # no story, no link to give


async def test_a_big_old_move_does_not_hide_a_new_one_from_the_page() -> None:
    """``GET /digest`` over several days: one row per stock and trading day."""
    st = Setup()
    moves = {uk(2026, 12, 16, 15, 0): 3.6, uk(2026, 12, 17, 15, 0): 2.7}
    for t, move in moves.items():
        c = cand("NVDA", at=t, move=move, tier=Tier.DIGEST, level=0, priority=3)
        await st.add(c, t)
    first, last = moves
    d = await st.builder.preview(first - M, last + M)
    assert sorted(i.move_pct or 0 for i in d.items) == [2.7, 3.6]


async def test_digested_level_from_rows_feeds_carry_over() -> None:
    """The step the digest showed is the carry-over baseline [O-41, O-63]."""
    st = Setup()
    s = story(E.EARNINGS, ticker="MSFT", story_id="e", primary=True, first_seen=NIGHT)
    await st.stories(s)
    await st.add(news_cand(s, NIGHT, tier=Tier.INTERRUPT, score=74, move=7.4), NIGHT)
    work = uk(2026, 12, 18, 9, 0)
    await st.builder.build("work_start", NIGHT - M, work, work)
    assert st.gates.stories["e"].digested_level == 7
    r = st.gates.apply(news_cand(s, work + M, tier=Tier.INTERRUPT, score=74, move=10.5), work + M)
    assert r.action == "new" and r.alert is not None and r.alert.tier is Tier.INTERRUPT


async def test_rebuild_keeps_digested_state() -> None:
    st = Setup()
    s = story(E.EARNINGS, ticker="MSFT", story_id="e", primary=True, first_seen=NIGHT)
    await st.stories(s)
    await st.add(news_cand(s, NIGHT, tier=Tier.INTERRUPT, score=74, move=7.4), NIGHT)
    work = uk(2026, 12, 18, 9, 0)
    await st.builder.build("work_start", NIGHT - M, work, work)
    fresh = bare_gates(CFG)
    fresh.rebuild_from_alerts(await st.store.alerts(), fresh.calendar.session_day(work))
    assert fresh.stories["e"].digested_level == 7
    r = fresh.apply(news_cand(s, work + M, tier=Tier.INTERRUPT, score=74, move=7.9), work + M)
    assert r.action == "update"


@pytest.mark.parametrize("reason", ["work_start", "wake", "restart"])
async def test_reason_values(reason: str) -> None:
    st = Setup()
    d = await st.builder.build(reason, None, NIGHT, NIGHT)
    assert d.reason.value == reason and d.items == []


@pytest.mark.parametrize("heavy", [False, True], ids=["8k_alone", "heavy_msft"])
async def test_flat_overnight_earnings_reach_the_0900_digest(heavy: bool) -> None:
    """Review #19 item 1: earnings at 21:30 UK with a flat price give a DIGEST row that is
    deferred, so the 09:00 digest is due and lists it first [O-16, O-47, O-01]."""
    from newsengine.scoring.decide import Decider
    from tests.fakes.scenarios import CAL, price_state

    st = Setup()
    outlets = ("reuters", "bloomberg") if heavy else ()
    earn = story(E.EARNINGS, ticker="MSFT", story_id="e", outlets=outlets, primary=True)
    earn = earn.model_copy(update={"first_seen": NIGHT, "last_seen": NIGHT})
    earn.first_seen_price = 100.0
    other = story(E.MAJOR_LEGAL, ticker="MSFT", story_id="o", outlets=("reuters", "cnbc", "wsj"))
    other = other.model_copy(update={"first_seen": NIGHT, "last_seen": NIGHT})
    await st.stories(earn, other)
    dec = Decider(CFG, CAL)
    for m in (1, 2, 5):
        t = NIGHT + m * M
        ps = price_state("MSFT", 0.1, t)
        st.gates.observe("MSFT", ps, t)
        for c in dec.evaluate("MSFT", t, ps, [earn, other]):
            await st.gates.submit(c, t, st.store)
    rows = await st.store.alerts(tiers=[Tier.DIGEST, Tier.DIGEST_PRIORITY])
    assert {r.story_id for r in rows} == {"e", "o"}
    assert all(r.tier is Tier.DIGEST and r.deferred for r in rows)
    work = uk(2026, 12, 18, 9, 0, 30)
    pending = await st.builder.pending_count(None, work)
    assert pending == 2
    assert st.builder.due(work, uk(2026, 12, 17, 9, 0), pending) == "work_start"
    d = await st.builder.build("work_start", None, work, work)
    assert [i.story_id for i in d.items] == ["e", "o"]


async def test_digest_row_inside_window_is_not_deferred() -> None:
    st = Setup()
    s = story(E.MAJOR_LEGAL, story_id="s")
    await st.stories(s)
    day = et(2026, 12, 17, 10, 0)
    await st.add(news_cand(s, day, tier=Tier.DIGEST, score=50), day)
    (row,) = await st.store.alerts()
    assert not row.deferred
    assert await st.builder.pending_count(None, day + M) == 0


async def test_rows_of_pushed_stories_are_superseded() -> None:
    """Review #19 item 3: a story pushed after its digest row leaves nothing pending, so a
    wake or restart never builds an empty digest."""
    from newsengine.digest.builder import SUPERSEDED

    st = Setup()
    s = story(E.MAJOR_LEGAL, story_id="s")
    await st.stories(s)
    night = uk(2026, 12, 18, 7, 0)  # quiet: the DIGEST row is deferred
    await st.add(news_cand(s, night, tier=Tier.DIGEST, score=56), night)
    day = uk(2026, 12, 18, 15, 0)
    await st.add(news_cand(s, day, tier=Tier.INTERRUPT, score=60, move=2.0), day)
    assert await st.builder.pending_count(None, day + M) == 0
    assert st.builder.due(day + M, None, 0, woke=True) is None
    d = await st.builder.build("wake", None, day + M, day + M)
    assert d.items == []
    (row,) = await st.store.alerts(tiers=[Tier.DIGEST])
    assert SUPERSEDED in row.delivered and DIGEST_DELIVERED not in row.delivered


async def _overnight_critical(st: Setup) -> tuple[Story, datetime]:
    from newsengine.scoring.decide import Decider
    from tests.fakes.scenarios import CAL, price_state

    s = story(E.TAKEOVER_TARGET, story_id="c", outlets=("reuters", "bloomberg"), primary=True)
    s = s.model_copy(update={"first_seen": NIGHT, "last_seen": NIGHT, "first_seen_price": 100.0})
    await st.stories(s)
    dec = Decider(CFG, CAL)

    async def poll(gates: AlertGates, t: datetime) -> list[str]:
        ps = price_state("NVDA", 0.2, t)
        gates.observe("NVDA", ps, t)
        out = []
        for c in dec.evaluate("NVDA", t, ps, [s]):
            r = await gates.submit(c, t, st.store)
            out.append(r.action if r.alert is None else f"{r.action}:{r.alert.tier.value}")
        return out

    st.poll = poll  # type: ignore[attr-defined]
    for m in (1, 2, 3):
        await poll(st.gates, NIGHT + m * M)
    return s, uk(2026, 12, 18, 9, 1)


async def test_update_after_digest_keeps_delivered_stamp() -> None:
    """Review #19: digest, then work-hour polls update the row, then a wake -> no repeat."""
    st = Setup()
    s, work = await _overnight_critical(st)
    d1 = await st.builder.build("work_start", None, work, work)
    assert [i.story_id for i in d1.items] == [s.id]
    for m in (5, 6, 7):
        await st.poll(st.gates, work + m * M)  # type: ignore[attr-defined]
    (row,) = await st.store.alerts(tiers=[Tier.DIGEST_PRIORITY])
    assert DIGEST_DELIVERED in row.delivered
    later = work + 120 * M
    assert await st.builder.pending_count(None, later) == 0
    assert st.builder.due(later, work, 0, woke=True) is None
    d2 = await st.builder.build("wake", None, later, later)
    assert d2.items == []


async def test_restart_after_digest_keeps_story_state() -> None:
    """Restart without a snapshot after the 04:00 ET reset: the overnight story's alert,
    digested state and O-66 conditions are rebuilt; it does not push again."""
    st = Setup()
    s, work = await _overnight_critical(st)
    await st.builder.build("work_start", None, work, work)
    fresh = bare_gates(CFG)
    await fresh.rebuild(st.store, work + 2 * M)
    state_ = fresh.stories[s.id]
    assert state_.digested_at == work and "critical_news" in state_.conds
    actions = []
    for m in (5, 6, 7, 30):
        actions += await st.poll(fresh, work + m * M)  # type: ignore[attr-defined]
    assert all(a.startswith("update") for a in actions), actions
    assert fresh.interrupts == []  # yesterday's rows do not spend today's budget


async def test_memory_store_update_never_clears_delivered() -> None:
    st = Setup()
    s = story(E.MAJOR_LEGAL, story_id="s")
    await st.add(news_cand(s, NIGHT, tier=Tier.DIGEST, score=50), NIGHT)
    (row,) = await st.store.alerts()
    stale = row.model_copy(deep=True)
    row.delivered = {DIGEST_DELIVERED: NIGHT + M}
    await st.store.update_alert(row)
    stale.reason = "patched"
    await st.store.update_alert(stale)  # an older copy without the stamp
    (after,) = await st.store.alerts()
    assert after.delivered == {DIGEST_DELIVERED: NIGHT + M} and after.reason == "patched"
