"""News rows of the decision table and their path through the gates (BUILD_PLAN P6b)
[D-07, D-08, O-14, O-15, O-16, O-33, O-35, O-38, O-41, O-63]."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import datetime, timedelta

import pytest

from newsengine.config import Settings
from newsengine.models import AlertKind, Corroboration, Story, Tier
from newsengine.prices.book import PriceState
from newsengine.scoring.candidates import AlertCandidate
from newsengine.scoring.decide import Decider
from newsengine.scoring.gates import AlertGates, GateResult
from newsengine.taxonomy import EventType
from tests.fakes.prices import et
from tests.fakes.scenarios import CAL, bare_gates, price_state, push, settings
from tests.fakes.stories import story

E = EventType
T0 = et(2026, 12, 17, 10, 0)  # 15:00 London, inside the work window
M = timedelta(minutes=1)


def state(price: float, t: datetime, ref: float = 100.0) -> PriceState:
    st = price_state("NVDA", (price / ref - 1) * 100, t, ref=ref)
    return dataclasses.replace(st, price=price)


class Flow:
    """One Decider + AlertGates pair; ``poll`` evaluates and applies every candidate."""

    def __init__(self, cfg: Settings | None = None) -> None:
        self.cfg = cfg or settings()
        self.decider = Decider(self.cfg, CAL)
        self.gates: AlertGates = bare_gates(self.cfg)
        self.log: list[tuple[AlertCandidate, GateResult]] = []

    def poll(
        self, t: datetime, price: float, stories: Sequence[Story], ref: float = 100.0
    ) -> list[tuple[AlertCandidate, GateResult]]:
        st = state(price, t, ref)
        self.gates.observe("NVDA", st, t)
        out = []
        for c in self.decider.evaluate("NVDA", t, st, stories):
            out.append((c, self.gates.apply(c, t)))
        self.log.extend(out)
        return out

    def pushes(self) -> list[GateResult]:
        return [
            r
            for _, r in self.log
            if r.action == "new" and r.alert is not None and r.alert.tier is Tier.INTERRUPT
        ]

    def new_rows(self, tier: Tier) -> list[GateResult]:
        return [r for _, r in self.log if r.action == "new" and r.alert and r.alert.tier is tier]


def heavy_earnings(**kw: object) -> Story:
    """MSFT-style results: 8-K + Reuters + Bloomberg -> N about 68, heavy, not critical."""
    kw.setdefault("first_seen", T0)
    kw.setdefault("first_seen_price", 100.0)
    return story(
        E.EARNINGS,
        outlets=("reuters", "bloomberg"),
        primary=True,
        **kw,  # type: ignore[arg-type]
    )


def test_p1_heavy_news_plus_early_move() -> None:
    f = Flow()
    s = heavy_earnings()
    ref = 101.6 / 1.004  # so that move_day is +0.4% while move_since_news is +1.6%
    first = f.poll(T0 + 5 * M, 101.6, [s], ref=ref)
    assert [c.tier for c, _ in first] == [Tier.DIGEST]  # one poll: not confirmed yet
    second = f.poll(T0 + 6 * M, 101.6, [s], ref=ref)
    (c, r) = second[0]
    assert c.tier is Tier.INTERRUPT and c.kind is AlertKind.EARLY_MOVE and c.priority == 1
    assert r.action == "new" and r.alert is not None
    a = r.alert
    assert a.tier is Tier.INTERRUPT and a.kind is AlertKind.EARLY_MOVE
    assert a.move_since_news_pct == pytest.approx(1.6)
    assert a.news_ref_price == 100.0
    assert a.news_ref_time == s.first_seen
    assert a.move_pct == pytest.approx(0.4)
    assert a.ref_price == pytest.approx(ref)
    assert a.corroboration is Corroboration.CONFIRMED
    assert a.dedupe_key == f"early_move|{s.id}|interrupt"
    assert a.score is not None and a.score >= 55
    assert len(f.pushes()) == 1


def test_p1_with_big_day_move_is_news_and_move() -> None:
    f = Flow()
    s = heavy_earnings(first_seen_price=102.5)
    for i in range(4):
        f.poll(T0 + (5 + i) * M, 104.6, [s])
    kinds = {c.kind for c, _ in f.log if c.origin == "news" and c.tier is Tier.INTERRUPT}
    assert kinds == {AlertKind.NEWS_AND_MOVE}  # move_day 4.6% >= 4%
    assert len(f.pushes()) == 1  # ladder row and P1 row are one story: one push


def test_move_before_news_does_not_count_for_early_bar() -> None:
    f = Flow()
    before = T0 - 20 * M
    for i in range(3):  # +1.8% day move reached before the story
        f.poll(before + i * M, 101.8, [])
    s = heavy_earnings(first_seen_price=101.8)  # price_at(first_seen) = 101.8
    for i in range(6):
        f.poll(T0 + (1 + i) * M, 101.8, [s])
    assert f.pushes() == []
    assert len(f.new_rows(Tier.DIGEST)) == 1


def test_early_bar_window_60_min() -> None:
    f = Flow()
    s = heavy_earnings()
    f.poll(T0 + 30 * M, 100.5, [s])
    for m in (75, 76, 77):  # reaches 1.6% only after the 60 min window
        f.poll(T0 + m * M, 101.6, [s])
    assert f.pushes() == []
    assert all(c.tier is Tier.DIGEST for c, _ in f.log)


def test_early_bar_uses_current_move_not_a_peak() -> None:
    f = Flow()
    s = heavy_earnings()
    f.poll(T0 + 58 * M, 101.7, [s])
    f.poll(T0 + 59 * M, 101.9, [s])
    assert len(f.pushes()) == 1
    later = f.poll(T0 + 80 * M, 101.0, [s])
    assert [r.action for _, r in later] == ["update"]  # one alert per story
    (c, _) = later[0]
    assert c.tier is Tier.DIGEST  # outside the window the P1 row no longer holds
    assert c.move_since_news == pytest.approx(1.0)  # the current value, not the 1.9% peak


def test_spike_reverted_before_story_turned_heavy_never_interrupts() -> None:
    """PR #19 review: +1.7% while the story is not heavy, back to flat, then the story turns
    heavy (enrichment found outlets) -> no early_move interrupt."""
    f = Flow()
    light = story(E.MAJOR_LEGAL, story_id="x", first_seen=T0, first_seen_price=100.0)
    for m in (5, 6, 7):
        f.poll(T0 + m * M, 101.7, [light])  # N about 42: digest row, not heavy
    for m in (10, 11):
        f.poll(T0 + m * M, 100.1, [light])
    heavy = light.model_copy(
        update={
            "outlets": ["bloomberg", "cnbc", "reuters"],
            "weighted_outlets_30m": 3.0,
            "tier1_outlets_30m": 3,
        }
    )
    for m in (40, 41, 42):
        out = f.poll(T0 + m * M, 100.1, [heavy])
        assert all(c.tier is not Tier.INTERRUPT for c, _ in out)
    assert f.pushes() == []
    # and once it is heavy, a fresh confirmed early move inside the window does push
    for m in (43, 44):
        f.poll(T0 + m * M, 101.6, [heavy])
    assert len(f.pushes()) == 1


def test_heavy_without_move_is_digest() -> None:
    # GOOGL DOJ antitrust suit (research 03 fixture): heavy, not a critical type, +0.9%
    f = Flow()
    doj = story(
        E.MAJOR_LEGAL,
        outlets=("reuters", "bloomberg", "cnbc"),
        first_seen=T0,
        first_seen_price=100.0,
    )
    for i in range(4):
        f.poll(T0 + (1 + i) * M, 100.9, [doj])
    assert f.pushes() == []
    rows = f.new_rows(Tier.DIGEST)
    assert len(rows) == 1 and rows[0].alert is not None
    assert rows[0].alert.story_id == doj.id
    assert "heavy, no early move" in " ".join(rows[0].trace)


def critical_takeover() -> Story:
    return story(
        E.TAKEOVER_TARGET,
        outlets=("reuters", "bloomberg"),
        primary=True,
        first_seen=T0,
        first_seen_price=100.0,
    )


def test_critical_news_without_move() -> None:
    f = Flow()
    s = critical_takeover()
    out = f.poll(T0 + M, 100.1, [s])
    (c, r) = out[0]
    assert c.kind is AlertKind.CRITICAL_NEWS and c.tier is Tier.INTERRUPT and c.priority == 2
    assert r.action == "new" and r.alert is not None and r.alert.tier is Tier.INTERRUPT
    assert r.alert.kind is AlertKind.CRITICAL_NEWS

    off = Flow(settings(alerts={"critical_news_interrupts": False}))
    out = off.poll(T0 + M, 100.1, [s])
    (c, r) = out[0]
    assert c.tier is Tier.DIGEST
    assert r.alert is not None and r.alert.tier is Tier.DIGEST
    assert off.pushes() == []


def test_critical_then_early_move_is_one_push() -> None:
    f = Flow()
    s = critical_takeover()
    f.poll(T0 + M, 100.2, [s])
    f.poll(T0 + 2 * M, 101.7, [s])
    f.poll(T0 + 3 * M, 101.8, [s])
    assert len(f.pushes()) == 1  # P1 updates the critical alert, no second push


def test_earnings_always_digest() -> None:
    f = Flow()
    weak = story(E.EARNINGS, confidence=0.36, first_seen=T0, first_seen_price=100.0)
    out = f.poll(T0 + M, 100.0, [weak])
    (c, r) = out[0]
    assert c.score is not None and c.score == pytest.approx(20.2, abs=0.1)
    assert c.tier is Tier.DIGEST and c.origin == "news"
    assert r.action == "new" and r.alert is not None and r.alert.tier is Tier.DIGEST
    assert r.alert.story_id == weak.id


def test_ambient_story_has_no_candidate() -> None:
    f = Flow()
    product = story(E.PRODUCT, outlets=("fool",), first_seen=T0, first_seen_price=100.0)
    assert f.poll(T0 + M, 100.0, [product]) == []


def test_opinion_day_zero_interrupts() -> None:
    f = Flow()
    stories = [
        story(
            E.OPINION if i % 2 else E.PRICE_EXPLAINER,
            story_id=f"op{i}",
            outlets=("fool", "zacks", "reuters"),
            first_seen=T0 + i * M,
            first_seen_price=100.0,
        )
        for i in range(40)
    ]
    for i in range(60):
        f.poll(T0 + (i + 1) * M, 100.0 + (0.1 if i % 2 else -0.1), stories)
    assert f.pushes() == []
    assert f.log == []


def test_single_source_marked() -> None:
    f = Flow()
    rumour = story(
        E.TAKEOVER_TARGET, outlets=("unknown-news.example",), first_seen=T0, first_seen_price=100.0
    )
    f.poll(T0 + 2 * M, 101.6, [rumour])
    f.poll(T0 + 3 * M, 101.6, [rumour])
    (push,) = f.pushes()
    assert push.alert is not None
    assert push.alert.corroboration is Corroboration.SINGLE_SOURCE
    assert push.alert.unconfirmed
    assert push.alert.kind is AlertKind.EARLY_MOVE


def test_no_first_seen_price_means_no_early_bar() -> None:
    f = Flow()
    s = heavy_earnings(first_seen_price=None)
    for i in range(3):
        f.poll(T0 + (1 + i) * M, 102.0, [s])
    assert f.pushes() == []
    (c, _) = f.log[0]
    assert c.news_ref_price is None and c.move_since_news is None


def test_ladder_row_with_story_carries_news_fields() -> None:
    f = Flow()
    s = story(E.PRODUCT, first_seen=T0, first_seen_price=101.0)  # ambient by itself
    for i in range(3):
        f.poll(T0 + (1 + i) * M, 104.5, [s])
    (push,) = f.pushes()
    a = push.alert
    assert a is not None and a.kind is AlertKind.NEWS_AND_MOVE and a.ladder_level == 4
    assert a.news_ref_price == 101.0 and a.news_ref_time == T0
    assert a.move_since_news_pct == pytest.approx((104.5 - 101.0) / 101.0 * 100)


def test_overnight_heavy_story_stays_attached_to_premarket_move() -> None:
    f = Flow()
    night = et(2026, 12, 17, 16, 30)  # after the close
    s = heavy_earnings(first_seen=night, first_seen_price=100.0)
    pre = et(2026, 12, 18, 7, 0)
    out = f.poll(pre, 104.5, [s])
    ladder = [c for c, _ in out if c.origin == "ladder"]
    assert ladder == [] or ladder[0].story_id == s.id
    f.poll(pre + 4 * M, 104.6, [s])
    ladder = [c for c, _ in f.log if c.origin == "ladder"]
    assert ladder and all(c.story_id == s.id for c in ladder)


def test_story_after_price_only_alert_does_not_push_twice() -> None:
    """O-15: a 4% price-only alert, then a heavy story with an early move: one push."""
    f = Flow()
    for i in range(4):
        f.poll(T0 + i * M, 104.3, [])
    assert len(f.pushes()) == 1
    s = heavy_earnings(first_seen=T0 + 5 * M, first_seen_price=104.3)
    for i in range(4):
        f.poll(T0 + (6 + i) * M, 106.1, [s])  # +1.7% since news, 6.1% on the day
    assert len(f.pushes()) == 1
    updates = [r for _, r in f.log if r.action == "update"]
    assert updates and updates[0].alert is not None and updates[0].alert.story_id == s.id


def test_confirmed_critical_bypasses_cooldown() -> None:
    """P6a review note 5: a second confirmed critical event on the same ticker within 60 min
    is pushed (cooldown bypassed), a non-critical one is not."""
    f = Flow()
    a = critical_takeover()
    f.poll(T0 + M, 100.1, [a])
    b = story(
        E.EXEC_EXIT,
        story_id="ceo",
        outlets=("reuters", "bloomberg"),
        primary=True,
        first_seen=T0 + 20 * M,
        first_seen_price=100.1,
    )
    out = f.poll(T0 + 21 * M, 100.1, [a, b])
    res = {c.story_id: r for c, r in out}
    assert res["ceo"].action == "new" and res["ceo"].alert is not None
    assert res["ceo"].alert.tier is Tier.INTERRUPT
    assert "cooldown:bypassed by confirmed critical news" in res["ceo"].trace
    assert len(f.pushes()) == 2

    # a same-priority price-only 4% step for the ticker is still held back by the cooldown
    later = T0 + 30 * M
    r = push(f.gates, "NVDA", later, move=4.3)
    assert r.alert is not None and r.alert.tier is Tier.DIGEST_PRIORITY
    assert "cooldown:60 min per ticker" in r.trace


def test_digested_story_pushes_when_it_climbed_a_step() -> None:
    """O-63: digested at 7%, 10.5% at the first poll inside the window -> push."""
    g = bare_gates()
    t = et(2026, 12, 18, 4, 1)  # 09:01 London
    g.mark_digested("dig", 7, t - M)
    from tests.unit.scoring.test_gates import news

    r = g.apply(news("MSFT", "dig", t, move=10.5), t)
    assert r.action == "new" and r.alert is not None and r.alert.tier is Tier.INTERRUPT
    r2 = g.apply(news("MSFT", "dig", t + M, move=7.5), t + M)
    assert r2.action == "update"
    g2 = bare_gates()
    g2.mark_digested("dig", 7, t - M)
    assert g2.apply(news("MSFT", "dig", t, move=7.6), t).action == "update"


def test_critical_alert_cap_exempt() -> None:
    f = Flow()
    f.gates.observe("NVDA", state(100.0, T0), T0)  # roll into the session day first
    f.gates.interrupts = [T0 - 10 * M, T0 - 5 * M]  # hourly cap spent
    out = f.poll(T0 + M, 100.0, [critical_takeover()])
    (_, r) = out[0]
    assert r.alert is not None and r.alert.tier is Tier.INTERRUPT
    assert r.alert.hourly_cap_exempt


async def test_overnight_earnings_digest_then_premarket() -> None:
    """MSFT-style earnings at 21:30 UK -> deferred; the 09:00 UK digest includes it; at the
    04:00 ET reset pre-market is +6% vs the pre-earnings close -> no interrupt in the same
    minute (or while it stays at that step); +7% later -> exactly one interrupt [O-41]."""
    from newsengine.digest.builder import DigestBuilder
    from newsengine.market.quiet import QuietHours
    from newsengine.store.memory import InMemoryStore
    from tests.fakes.scenarios import uk

    cfg = settings()
    f = Flow(cfg)
    store = InMemoryStore()
    builder = DigestBuilder(store, QuietHours(cfg.quiet_hours), cfg, gates=f.gates)
    night = uk(2026, 12, 17, 21, 30)
    s = heavy_earnings(first_seen=night, first_seen_price=100.0)

    async def poll(t: datetime, price: float) -> None:
        st = state(price, t, 100.0)  # ref: the pre-earnings regular close
        f.gates.observe("NVDA", st, t)
        for c in f.decider.evaluate("NVDA", t, st, [s]):
            f.log.append((c, await f.gates.submit(c, t, store)))

    for m in (1, 2, 5, 8, 12):  # after-hours: +2% since the news, confirmed 3+ min apart
        await poll(night + m * M, 102.0)
    assert f.pushes() == []
    deferred = await store.alerts(tiers=[Tier.DIGEST_PRIORITY])
    assert len(deferred) == 1 and deferred[0].deferred and deferred[0].story_id == s.id

    work = uk(2026, 12, 18, 9, 0)  # = 04:00 ET, the ladder reset
    reason = builder.due(work, uk(2026, 12, 17, 9, 0), await builder.pending_count(None, work))
    assert reason == "work_start"
    digest = await builder.build(reason, None, work, work)
    assert [i.story_id for i in digest.items] == [s.id]

    for m in (0, 1, 4, 8, 12):  # pre-market +6%: confirmed 4% step, same story
        await poll(work + m * M, 106.0)
    assert f.pushes() == []
    for m in (20, 21, 24, 28):  # +7.2%: one more ladder step
        await poll(work + m * M, 107.2)
    (push,) = f.pushes()
    assert push.alert is not None and push.alert.story_id == s.id
    assert push.alert.tier is Tier.INTERRUPT
    assert push.alert.move_pct is not None and push.alert.move_pct >= 7.0


def test_early_move_first_true_after_digest_pushes_once() -> None:
    """O-66: digested while flat, the early move starts after the digest -> one push."""
    f = Flow()
    s = heavy_earnings()
    f.poll(T0 + M, 100.1, [s])
    assert len(f.new_rows(Tier.DIGEST)) == 1
    f.gates.mark_digested(s.id, 0, T0 + 10 * M)  # a wake digest delivered it
    for m in (15, 16, 17, 20):
        f.poll(T0 + m * M, 101.7, [s])
    (push,) = f.pushes()
    assert push.alert is not None and push.alert.kind is AlertKind.EARLY_MOVE
    assert "story:digested, new early_move after the digest" in push.trace


def test_early_move_true_before_digest_does_not_repush() -> None:
    f = Flow()
    s = heavy_earnings()
    f.gates.observe("NVDA", state(100.0, T0), T0)
    f.gates.last_interrupt["NVDA"] = (T0 - 5 * M, 1)  # cooldown: the early move is held
    f.poll(T0 + M, 101.7, [s])
    f.poll(T0 + 2 * M, 101.7, [s])
    assert f.pushes() == []
    assert len(f.new_rows(Tier.DIGEST_PRIORITY)) == 1
    f.gates.mark_digested(s.id, 0, T0 + 10 * M)
    for m in (15, 16, 17):
        out = f.poll(T0 + m * M, 101.8, [s])
        assert [r.action for _, r in out] == ["update"]
    assert f.pushes() == []


def test_critical_confirmed_after_digest_pushes_once() -> None:
    f = Flow()
    seed = story(E.GOV_ACTION, story_id="g", first_seen=T0, first_seen_price=100.0)  # 53.6
    f.poll(T0 + M, 100.0, [seed])
    assert len(f.new_rows(Tier.DIGEST)) == 1
    f.gates.mark_digested("g", 0, T0 + 10 * M)
    confirmed = seed.model_copy(
        update={
            "outlets": ["bloomberg", "reuters"],
            "weighted_outlets_30m": 2.0,
            "tier1_outlets_30m": 2,
            "corroboration": Corroboration.CONFIRMED,
        }
    )
    for m in (15, 16, 17):
        f.poll(T0 + m * M, 100.0, [confirmed])
    (push,) = f.pushes()
    assert push.alert is not None and push.alert.kind is AlertKind.CRITICAL_NEWS


def test_critical_before_digest_does_not_repush() -> None:
    f = Flow()
    night = et(2026, 12, 17, 16, 30)  # 21:30 London: deferred
    s = critical_takeover().model_copy(update={"first_seen": night, "last_seen": night})
    f.poll(night + M, 100.0, [s])
    assert len(f.new_rows(Tier.DIGEST_PRIORITY)) == 1
    work = et(2026, 12, 18, 9, 30)
    f.gates.mark_digested(s.id, 0, work - M)
    out = f.poll(work, 100.0, [s])
    assert [r.action for _, r in out] == ["update"]
    assert f.pushes() == []
