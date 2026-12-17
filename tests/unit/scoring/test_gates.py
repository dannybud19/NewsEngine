"""AlertGates (ARCH 10.3) [O-13, O-24, O-38, O-40, O-41, O-47, O-49, O-50, O-51]."""

from __future__ import annotations

import json
from datetime import timedelta

from newsengine.models import AlertKind, Corroboration, ReferenceType, Tier
from newsengine.scoring.decide import Decider
from newsengine.scoring.gates import AlertGates
from newsengine.store.memory import InMemoryStore
from tests.fakes.prices import et, quote
from tests.fakes.scenarios import (
    CAL,
    DAY,
    bare_gates,
    cand,
    fake_story_ref,
    make_rig,
    price_path,
    price_state,
    push,
    run_scenario,
    settings,
    uk,
)

T = et(2026, 12, 17, 10, 0)  # 15:00 London, inside the work window
M = timedelta(minutes=1)


def news(ticker: str, story: str, t, *, tier: Tier = Tier.INTERRUPT, move: float = 1.0, **kw):  # type: ignore[no-untyped-def]
    kw.setdefault("kind", AlertKind.NEWS_AND_MOVE)
    kw.setdefault("priority", 1)
    return cand(ticker, at=t, move=move, tier=tier, origin="news", level=None, story_id=story, **kw)


# ------------------------------------------------------------------ ladder and hysteresis


def test_hysteresis_one_alert() -> None:
    rig = make_rig()
    price_path(rig, "NVDA", T, [3.8, 4.1, 3.9, 4.2, 4.1, 4.1, 4.0, 4.1, 3.9, 4.2])
    assert len(rig.pushes()) == 1


def test_ladder_bypasses_cooldown() -> None:
    rig = make_rig()
    path = [4.2] * 20 + [7.2] * 4  # 4% at 10:00, 7% at 10:20
    price_path(rig, "NVDA", T, path)
    pushes = rig.pushes()
    assert [p.alert.ladder_level for p in pushes if p.alert] == [4, 7]
    assert pushes[1].alert is not None and pushes[1].alert.created_at - T < timedelta(minutes=25)
    assert "cooldown:bypassed by ladder escalation" in pushes[1].trace


def test_rearm_below_three() -> None:
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2, 2.9])
    price_path(rig, "NVDA", T + timedelta(minutes=70), [4.2, 4.2, 4.2])
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert len(pushes) == 2
    assert [a.arm for a in pushes] == [0, 1]  # O-51: re-armed alert has a new key
    assert pushes[0].dedupe_key != pushes[1].dedupe_key


def test_no_rearm_above_three() -> None:
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2, 3.1])
    price_path(rig, "NVDA", T + timedelta(minutes=70), [4.2, 4.2, 4.2])
    assert len(rig.pushes()) == 1


def test_rearm_inside_cooldown_goes_to_digest_priority() -> None:
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2, 2.5, 4.2, 4.2, 4.2])
    new = [r.alert for r in rig.new() if r.alert]
    assert [a.tier for a in new] == [Tier.INTERRUPT, Tier.DIGEST_PRIORITY]
    assert "cooldown:60 min per ticker" in new[1].gate_trace


# ------------------------------------------------------------------ cooldown and budget


def test_cooldown_blocks_same_priority() -> None:
    g = bare_gates()
    a = g.apply(news("NVDA", "s1", T), T)
    b = g.apply(news("NVDA", "s2", T + timedelta(minutes=30)), T + timedelta(minutes=30))
    assert a.alert is not None and a.alert.tier is Tier.INTERRUPT
    assert b.action == "new" and b.alert is not None and b.alert.tier is Tier.DIGEST_PRIORITY
    # a higher priority (lower number) gets through the cooldown
    c = g.apply(
        news("NVDA", "s3", T + timedelta(minutes=31), priority=0), T + timedelta(minutes=31)
    )
    assert c.alert is not None and c.alert.tier is Tier.INTERRUPT


def test_global_budget_two_per_hour_six_per_day() -> None:
    g = bare_gates()
    t = et(2026, 12, 17, 5, 0)  # 10:00 London
    r1 = push(g, "NVDA", t)
    r2 = push(g, "AAPL", t + 5 * M)
    r3 = push(g, "MSFT", t + 10 * M)
    assert [r.alert.tier for r in (r1, r2, r3) if r.alert] == [
        Tier.INTERRUPT,
        Tier.INTERRUPT,
        Tier.DIGEST_PRIORITY,  # 3rd in the hour
    ]
    assert any("budget:spent" in x for x in r3.trace)
    # fill the day: 6 interrupts across 3 hours (2 per hour, different tickers)
    later = [
        news("GOOGL", "g1", t + timedelta(minutes=65)),
        news("AMZN", "z1", t + timedelta(minutes=70)),
        news("NVDA", "n1", t + timedelta(minutes=130)),
        news("AAPL", "a1", t + timedelta(minutes=135)),
    ]
    for c in later:
        assert c.observed_at is not None
        res = g.apply(c, c.observed_at)
        assert res.alert is not None and res.alert.tier is Tier.INTERRUPT
    assert len(g.interrupts) == 6
    seventh = g.apply(news("MSFT", "m1", t + timedelta(minutes=200)), t + timedelta(minutes=200))
    assert seventh.alert is not None and seventh.alert.tier is Tier.DIGEST_PRIORITY
    assert any("6/day" in x for x in seventh.trace)


def test_ten_percent_after_hourly_budget_spent() -> None:
    g = bare_gates()
    t = et(2026, 12, 17, 5, 0)
    push(g, "AAPL", t)
    push(g, "MSFT", t + 5 * M)
    res = push(g, "NVDA", t + 10 * M, move=10.4, level=10)
    assert res.alert is not None and res.alert.tier is Tier.INTERRUPT
    assert res.alert.hourly_cap_exempt is True
    assert len(g.interrupts) == 3  # still counted


def test_seven_percent_exempt_from_daily_cap() -> None:
    """O-49: the daily cap does not silence a >=7% step either."""
    g = bare_gates()
    t = et(2026, 12, 17, 5, 0)
    for i, (tk, sid) in enumerate(
        [("AAPL", "a"), ("MSFT", "b"), ("GOOGL", "c"), ("AMZN", "d"), ("AAPL", "e"), ("MSFT", "f")]
    ):
        at = t + timedelta(minutes=65 * (i // 2) + 5 * (i % 2))
        assert g.apply(news(tk, sid, at), at).alert is not None
    assert len(g.interrupts) == 6
    at = t + timedelta(minutes=300)
    four = push(g, "NVDA", at, move=4.5, level=4)
    assert four.alert is not None and four.alert.tier is Tier.DIGEST_PRIORITY
    seven = push(g, "NVDA", at + 10 * M, move=7.5, level=7)
    assert seven.alert is not None and seven.alert.tier is Tier.INTERRUPT
    assert seven.alert.hourly_cap_exempt


def test_critical_news_exempt_from_hourly_cap() -> None:
    g = bare_gates()
    t = et(2026, 12, 17, 5, 0)
    push(g, "AAPL", t)
    push(g, "MSFT", t + 5 * M)
    crit = news(
        "NVDA",
        "c1",
        t + 10 * M,
        kind=AlertKind.CRITICAL_NEWS,
        priority=2,
        corroboration=Corroboration.CONFIRMED,
        move=0.2,
    )
    res = g.apply(crit, t + 10 * M)
    assert res.alert is not None and res.alert.tier is Tier.INTERRUPT
    assert res.alert.hourly_cap_exempt is True
    # single-source critical news is not exempt
    weak = news(
        "GOOGL",
        "c2",
        t + 11 * M,
        kind=AlertKind.CRITICAL_NEWS,
        priority=2,
        corroboration=Corroboration.SINGLE_SOURCE,
    )
    res2 = g.apply(weak, t + 11 * M)
    assert res2.alert is not None and res2.alert.tier is Tier.DIGEST_PRIORITY


# ------------------------------------------------------------------ hold and one-per-story


def test_price_only_held_one_poll() -> None:
    g = bare_gates()
    r1 = g.apply(cand("NVDA", at=T), T)
    assert r1.action == "hold" and r1.alert is None
    again = g.apply(cand("NVDA", at=T), T)  # same poll again: still held
    assert again.action == "hold"
    r2 = g.apply(cand("NVDA", at=T + M), T + M)
    assert r2.action == "new" and r2.alert is not None
    assert "hold:released" in r2.trace and "peers:calm" in r2.trace


def test_hold_dropped_when_move_fades() -> None:
    g = bare_gates()
    assert g.apply(cand("NVDA", at=T), T).action == "hold"
    g.observe("NVDA", price_state("NVDA", 3.5, T + M), T + M)  # fell back below 4%
    assert g.apply(cand("NVDA", at=T + 2 * M), T + 2 * M).action == "hold"  # a fresh hold


def test_one_alert_per_story_updates_after() -> None:
    g = bare_gates()
    results = [
        g.apply(news("NVDA", "s1", T + timedelta(minutes=m)), T + timedelta(minutes=m))
        for m in (0, 20, 45, 90, 120)
    ]
    assert [r.action for r in results] == ["new", "update", "update", "update", "update"]
    first = results[0].alert
    assert first is not None
    assert all(r.alert is not None and r.alert.id == first.id for r in results[1:])


def test_digest_to_interrupt_upgrade_once() -> None:
    g = bare_gates()
    d = g.apply(news("NVDA", "s2", T, tier=Tier.DIGEST), T)
    assert d.action == "new" and d.alert is not None and d.alert.tier is Tier.DIGEST
    up = g.apply(news("NVDA", "s2", T + 10 * M), T + 10 * M)
    assert up.action == "new" and up.alert is not None and up.alert.tier is Tier.INTERRUPT
    assert "story:upgrade to interrupt" in up.trace
    more = [
        g.apply(news("NVDA", "s2", T + timedelta(minutes=m)), T + timedelta(minutes=m))
        for m in (20, 30)
    ]
    assert [r.action for r in more] == ["update", "update"]
    assert g.apply(news("NVDA", "s2", T + 40 * M, tier=Tier.DIGEST), T + 40 * M).action == (
        "update"
    )


def test_digested_story_needs_one_more_ladder_step() -> None:
    g = bare_gates()
    pre = et(2026, 12, 18, 4, 1)  # 09:01 London, just after the 04:00 ET reset
    g.mark_digested("s3", 0, uk(2026, 12, 18, 9, 0))
    r1 = g.apply(news("MSFT", "s3", pre, move=6.0), pre)
    assert r1.action == "update"
    r2 = g.apply(news("MSFT", "s3", pre + 5 * M, move=6.4), pre + 5 * M)
    assert r2.action == "update"
    r3 = g.apply(news("MSFT", "s3", pre + 10 * M, move=7.1), pre + 10 * M)
    assert r3.action == "new" and r3.alert is not None and r3.alert.tier is Tier.INTERRUPT
    r4 = g.apply(news("MSFT", "s3", pre + 15 * M, move=7.3), pre + 15 * M)
    assert r4.action == "update"


def test_story_attaches_to_price_only_alert() -> None:
    """O-15: a story found after a price-only alert updates it, no second push."""
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.4, 4.4, 4.4])
    assert len(rig.pushes()) == 1
    s = fake_story_ref("NVDA", "late", T + 5 * M)
    out = rig.poll(T + 5 * M, {"NVDA": 4.5}, stories={"NVDA": [s]})
    (_, res) = out[0]
    assert res.action == "update" and res.alert is not None and res.alert.story_id == "late"
    assert len(rig.pushes()) == 1


def test_story_alert_pushes_higher_ladder_step() -> None:
    rig = make_rig()
    s = fake_story_ref("NVDA", "s9", T)
    stories = {"NVDA": [s]}
    price_path(rig, "NVDA", T, [4.4, 4.4, 4.6, 7.3, 7.3, 7.4], stories=stories)
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert [(a.kind, a.ladder_level) for a in pushes] == [
        (AlertKind.NEWS_AND_MOVE, 4),
        (AlertKind.NEWS_AND_MOVE, 7),
    ]


# ------------------------------------------------------------------ interrupt window


def test_interrupt_window_defers() -> None:
    g = bare_gates()
    night = uk(2026, 12, 17, 21, 30)
    r = g.apply(news("NVDA", "s1", night), night)
    assert r.alert is not None and r.alert.tier is Tier.DIGEST_PRIORITY and r.alert.deferred
    evening = uk(2026, 12, 17, 19, 0)  # 14:00 ET: US regular session, but after UK work
    assert CAL.session_at(evening).value == "regular"
    r2 = g.apply(news("AAPL", "s2", evening), evening)
    assert r2.alert is not None and r2.alert.tier is Tier.DIGEST_PRIORITY and r2.alert.deferred
    day = uk(2026, 12, 17, 15, 0)
    r3 = g.apply(news("MSFT", "s3", day), day)
    assert r3.alert is not None and r3.alert.tier is Tier.INTERRUPT and not r3.alert.deferred


def test_quiet_breakthrough_list() -> None:
    cfg = settings(alerts={"quiet_hours_breakthrough": ["EARNINGS"]})
    g = bare_gates(cfg)
    night = uk(2026, 12, 17, 21, 30)
    r = g.apply(news("MSFT", "e1", night, event_type="earnings"), night)
    assert r.alert is not None and r.alert.tier is Tier.INTERRUPT
    other = g.apply(news("AAPL", "o1", night, event_type="product"), night)
    assert other.alert is not None and other.alert.tier is Tier.DIGEST_PRIORITY


def test_quiet_breakthrough_pct() -> None:
    g = bare_gates(settings(alerts={"quiet_breakthrough_pct": 10.0}))
    night = uk(2026, 12, 17, 21, 30)
    big = push(g, "NVDA", night, move=11.0, level=10)
    assert big.alert is not None and big.alert.tier is Tier.INTERRUPT


def test_backfill_never_interrupts() -> None:
    g = bare_gates()
    r = g.apply(news("NVDA", "b1", T, is_backfill=True), T)
    assert r.alert is not None and r.alert.tier is Tier.DIGEST_PRIORITY and r.alert.is_backfill


# ------------------------------------------------------------------ day reset, references, keys


def test_reset_at_0400_et() -> None:
    g = bare_gates()
    t = et(2026, 12, 17, 5, 0)
    for i, tk in enumerate(["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"]):
        push(g, tk, t + timedelta(minutes=65 * (i // 2) + 5 * (i % 2)))
    g.apply(news("NVDA", "x", t + timedelta(minutes=200)), t + timedelta(minutes=200))
    assert len(g.interrupts) == 6
    late = et(2026, 12, 18, 3, 59)  # still Dec 17's session day
    assert CAL.session_day(late) == DAY
    nxt = et(2026, 12, 18, 4, 5)  # 09:05 London, new session day
    r = push(g, "NVDA", nxt)
    assert r.alert is not None and r.alert.tier is Tier.INTERRUPT
    assert r.alert.session_day.isoformat() == "2026-12-18"
    assert r.alert.dedupe_key.endswith("|arm:0|2026-12-18")
    assert len(g.interrupts) == 1


def test_reference_fields_on_every_alert() -> None:
    rig = run_scenario(
        {
            "NVDA": [0.0, 2.6, 2.6, 4.3, 4.3, 4.3, 7.5, 7.5, 7.5],
            "AAPL": [-3.5, -3.5, -4.2, -4.2, -4.2, -4.2, -4.2, -4.2, -4.2],
            "MSFT": [-3.4, -3.4, -3.4, -3.4, -3.4, -3.4, -3.4, -3.4, -3.4],
            "AMZN": [-3.3, -3.3, -3.3, -3.3, -3.3, -3.3, -3.3, -3.3, -3.3],
        },
        T,
    )
    alerts = [r.alert for r in rig.new() if r.alert]
    kinds = {a.kind for a in alerts}
    assert AlertKind.MARKET_WIDE in kinds and AlertKind.PRICE_ONLY in kinds
    assert any(a.tier is Tier.DIGEST for a in alerts)
    for a in alerts:
        assert a.ref_price > 0
        assert a.reference_type is ReferenceType.PREV_REGULAR_CLOSE
        assert a.ref_time is not None and a.ref_time == CAL.previous_regular_close(T)


def test_dedupe_key_set_per_origin() -> None:
    g = bare_gates(peers={})
    ladder = push(g, "NVDA", T)
    assert ladder.alert is not None
    assert ladder.alert.dedupe_key == "price_only|NVDA|ladder:4|up|arm:0|2026-12-17"
    story = g.apply(news("AAPL", "s1", T + 2 * M), T + 2 * M)
    assert story.alert is not None and story.alert.dedupe_key == "news_and_move|s1|interrupt"
    peers = {
        "AAPL": price_state("AAPL", -3.5, T),
        "MSFT": price_state("MSFT", -3.4, T),
    }
    g2 = bare_gates(peers=peers)
    for tk, st in peers.items():
        g2.observe(tk, st, T)
    grp = push(g2, "AMZN", T, move=-4.2)
    assert grp.alert is not None and grp.alert.kind is AlertKind.MARKET_WIDE
    assert grp.alert.dedupe_key.startswith("market_wide|mw|down|2026-12-17T15:01Z|")


def test_in_memory_dedupe_backstop() -> None:
    g = bare_gates()
    r = g.apply(news("NVDA", "s1", T, tier=Tier.DIGEST), T)
    assert r.alert is not None
    g.stories.clear()  # even if the story state is lost, the key is still known
    assert g.apply(news("NVDA", "s1", T + M, tier=Tier.DIGEST), T + M).action == "drop"


async def test_submit_uses_store_backstop() -> None:
    store = InMemoryStore()
    g = bare_gates()
    r = await g.submit(news("NVDA", "s1", T), T, store)
    assert r.action == "new"
    other = bare_gates()  # a second process with empty state
    dup = await other.submit(news("NVDA", "s1", T + M), T + M, store)
    assert dup.action == "drop" and "dedupe:store has key" in dup.trace
    upd = await g.submit(news("NVDA", "s1", T + 2 * M), T + 2 * M, store)
    assert upd.action == "update"


def test_provisional_reference_holds_price_only() -> None:
    rig = make_rig()
    for i in range(4):
        t = T + i * M
        rig.book.update(quote(104.5, t, pc=100.0, ticker="NVDA"))  # undated close
        st = rig.book.state("NVDA", t)
        assert st.ref_provisional
        rig.gates.observe("NVDA", st, t)
        for c in rig.decider.evaluate("NVDA", t, st):
            res = rig.gates.apply(c, t)
            assert res.action == "hold" and "ref:provisional" in res.trace[-1]
    # the dated close arrives: counts restart, then confirm, hold, push
    price_path(rig, "NVDA", T + 5 * M, [4.5, 4.5, 4.5])
    assert len(rig.pushes()) == 1


def test_digest_row_skipped_after_ladder_step() -> None:
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2, 2.7, 2.7, 2.7])
    tiers = [r.alert.tier for r in rig.new() if r.alert]
    assert tiers == [Tier.INTERRUPT]
    drops = [r for _, _, r in rig.results if r.action == "drop"]
    assert drops and drops[-1].trace[-1] == "ladder:digest row already done"


# ------------------------------------------------------------------ restart, snapshot, wake [O-41]


async def test_rebuild_from_stored_alerts_no_realert() -> None:
    store = InMemoryStore()
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2])  # pushed at 15:02 London
    for r in rig.new():
        assert r.alert is not None and await store.add_alert(r.alert)
    # restart at 15:20 London: empty gates and decider, then rebuild from today's alerts
    restart = T + timedelta(minutes=20)
    fresh = AlertGates(rig.cfg, rig.gates.quiet, CAL, rig.clock, peers=lambda: dict(rig.states))
    assert await fresh.rebuild(store, restart) == 1
    rig.gates = fresh
    rig.decider = Decider(rig.cfg, CAL)
    before = len(rig.results)
    price_path(rig, "NVDA", restart, [4.5] * 6)
    assert [r for _, _, r in rig.results[before:] if r.action == "new"] == []


def test_restart_without_rebuild_would_realert() -> None:
    """Control for the test above: with no rebuild the same move pushes again."""
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2])
    rig.gates = AlertGates(rig.cfg, rig.gates.quiet, CAL, rig.clock, peers=lambda: dict(rig.states))
    rig.decider = Decider(rig.cfg, CAL)
    price_path(rig, "NVDA", T + 20 * M, [4.5] * 4)
    assert len(rig.pushes()) == 2


def test_rebuild_keeps_arm_and_budget() -> None:
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2, 2.0])
    price_path(rig, "NVDA", T + 70 * M, [4.2, 4.2, 4.2])
    alerts = [r.alert for r in rig.new() if r.alert]
    g = bare_gates()
    g.rebuild_from_alerts(alerts, DAY)
    assert g.ladders["NVDA"].arm == 1
    assert len(g.interrupts) == 2
    assert g.apply(cand("NVDA", at=T + 80 * M, move=4.4), T + 80 * M).action == "drop"


def test_state_snapshot_roundtrip() -> None:
    rig = run_scenario(
        {"NVDA": [4.2, 4.2, 4.2, 4.3], "AAPL": [2.6, 2.6, 2.6, 4.1]},
        T,
    )
    g = rig.gates
    g.mark_digested("sx", 4, T)
    g.apply(news("MSFT", "s1", T + 5 * M), T + 5 * M)
    snap = json.loads(json.dumps(g.state_snapshot()))
    g2 = bare_gates()
    g2.restore(snap)
    assert g2.state_snapshot() == snap
    # behaviour survives: the NVDA level stays fired, the story stays one alert
    assert g2.apply(cand("NVDA", at=T + 6 * M, move=4.4), T + 6 * M).action == "drop"
    assert g2.apply(news("MSFT", "s1", T + 7 * M), T + 7 * M).action == "update"
    assert g2.holds.keys() == g.holds.keys()
    # unknown versions are ignored
    g3 = bare_gates()
    g3.restore({"version": 99})
    assert g3.keys == set()


def test_wake_while_move_persists() -> None:
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2])  # alert at 15:02 London
    assert len(rig.pushes()) == 1
    wake = T + timedelta(hours=1)  # laptop slept one hour
    out = run_scenario({"NVDA": [4.6] * 4, "AAPL": [5.0] * 4}, wake, rig=rig)
    pushes = [p.alert for p in out.pushes() if p.alert]
    assert [a.tickers for a in pushes] == [["NVDA"], ["AAPL"]]  # only the new mover fires


def test_overnight_earnings_carry_over() -> None:
    """MSFT earnings deferred at 21:30 London, digest at 09:00, pre-market +6%: one digest
    entry, no interrupt in the same minute; an interrupt only at the next step (7%)."""
    g = bare_gates()
    night = uk(2026, 12, 17, 21, 30)
    r = g.apply(news("MSFT", "earn", night, move=6.0, event_type="earnings"), night)
    assert r.alert is not None and r.alert.tier is Tier.DIGEST_PRIORITY and r.alert.deferred
    digest_at = uk(2026, 12, 18, 9, 0)
    g.mark_digested("earn", g.rung_of(6.0), digest_at)
    same_minute = g.apply(news("MSFT", "earn", digest_at, move=6.0), digest_at)
    assert same_minute.action == "update" and same_minute.alert is not None
    assert same_minute.alert.id == r.alert.id
    later = digest_at + timedelta(minutes=30)
    step = g.apply(news("MSFT", "earn", later, move=7.2), later)
    assert step.action == "new" and step.alert is not None
    assert step.alert.tier is Tier.INTERRUPT


# ------------------------------------------------------------------ review #18 fixes


def test_news_alert_with_big_move_exempt_from_caps() -> None:
    """Review #18 item 2: a >=7% move is cap-exempt whatever the candidate's origin."""
    g = bare_gates()
    t = et(2026, 12, 17, 5, 0)
    push(g, "AAPL", t)
    push(g, "MSFT", t + 5 * M)
    big = g.apply(news("NVDA", "n7", t + 10 * M, move=-7.4), t + 10 * M)
    assert big.alert is not None and big.alert.tier is Tier.INTERRUPT
    assert big.alert.hourly_cap_exempt
    small = g.apply(news("GOOGL", "n2", t + 11 * M, move=2.0), t + 11 * M)
    assert small.alert is not None and small.alert.tier is Tier.DIGEST_PRIORITY


async def test_rearm_survives_restart() -> None:
    """Review #18 item 3: 4% alert, dip to 2% (re-arm), restart at 3.5%, rise to 4.6%."""
    store = InMemoryStore()
    rig = make_rig()
    price_path(rig, "NVDA", T, [4.2, 4.2, 4.2])
    for r in rig.new():
        assert r.alert is not None and await store.add_alert(r.alert)
    dip = T + 70 * M
    rig.book.update(
        quote(102.0, dip, pc=100.0, pc_date=CAL.previous_regular_close(dip).date(), ticker="NVDA")
    )
    state = rig.book.state("NVDA", dip)
    assert await rig.gates.observe_persist("NVDA", state, dip, store) is True
    assert rig.gates.ladders["NVDA"].arm == 1
    restart = dip + 5 * M
    fresh = AlertGates(rig.cfg, rig.gates.quiet, CAL, rig.clock, peers=lambda: dict(rig.states))
    await fresh.rebuild(store, restart)
    assert fresh.ladders["NVDA"].arm == 1
    rig.gates, rig.decider = fresh, Decider(rig.cfg, CAL)
    price_path(rig, "NVDA", restart, [3.5, 4.6, 4.6, 4.6])
    assert len(rig.pushes()) == 2
    assert rig.pushes()[-1].alert is not None and rig.pushes()[-1].alert.arm == 1


def test_rebuild_keeps_snapshot_arm() -> None:
    g = bare_gates()
    first = push(g, "NVDA", T)
    assert first.alert is not None
    assert g.observe("NVDA", price_state("NVDA", 2.0, T + 5 * M), T + 5 * M) is True
    assert g.observe("NVDA", price_state("NVDA", 2.0, T + 6 * M), T + 6 * M) is False
    snap = g.state_snapshot()
    g2 = bare_gates()
    g2.restore(snap)
    g2.rebuild_from_alerts([first.alert], DAY)
    assert g2.ladders["NVDA"].arm == 1
    # a record for another day is ignored
    rec = g.arm_record(T)
    assert AlertGates.arms_from_record(rec, DAY) == {"NVDA": 1}
    assert AlertGates.arms_from_record(rec, DAY + timedelta(days=1)) == {}
    assert AlertGates.arms_from_record(None, DAY) == {}


def test_one_deferred_row_per_story_across_dst_reset() -> None:
    """Review #18 item 4: outside the window a story keeps one DIGEST_PRIORITY row until the
    next digest, also across the 04:00 ET reset, which is 08:00 London in the DST-mismatch
    weeks (US on EDT from 14 Mar 2027, UK on GMT until 28 Mar 2027)."""
    g = bare_gates()
    night = uk(2027, 3, 16, 20, 30)  # 16:30 ET, after-hours earnings
    kw = {"kind": AlertKind.NEWS_AND_MOVE, "story_id": "earn", "event_type": "earnings"}
    r1 = g.apply(cand("MSFT", at=night, move=4.5, level=4, **kw), night)
    assert r1.action == "new" and r1.alert is not None
    assert r1.alert.tier is Tier.DIGEST_PRIORITY and r1.alert.deferred
    later = uk(2027, 3, 16, 22, 0)
    r2 = g.apply(cand("MSFT", at=later, move=7.4, level=7, **kw), later)
    assert r2.action == "update" and r2.alert is not None and r2.alert.id == r1.alert.id
    assert r2.alert.ladder_level == 7 and r2.alert.move_pct == 7.4  # highest step kept
    reset = uk(2027, 3, 17, 8, 1)  # 04:01 ET: new session day, still before work hours
    assert CAL.session_day(reset).isoformat() == "2027-03-17"
    assert g.quiet.is_quiet(reset)
    r3 = g.apply(cand("MSFT", at=reset, move=6.8, level=4, **kw), reset)
    assert r3.action == "update" and r3.alert is not None and r3.alert.id == r1.alert.id
    assert r3.alert.move_pct == 7.4
    assert [a.id for a in g.story_alerts.values()] == [r1.alert.id]  # one digest row
    # once the digest window opens, normal rules apply again
    work = uk(2027, 3, 17, 9, 30)
    g.mark_digested("earn", 7, uk(2027, 3, 17, 9, 0))
    same = g.apply(cand("MSFT", at=work, move=7.5, level=7, **kw), work)
    assert same.action == "update"  # digested at 7%: needs the next step
    r4 = g.apply(cand("MSFT", at=work + 5 * M, move=10.6, level=10, **kw), work + 5 * M)
    assert r4.action == "new" and r4.alert is not None and r4.alert.tier is Tier.INTERRUPT


# ------------------------------------------------------------------ after hours [O-76]


def test_after_hours_drop_climbs_ladder_from_todays_close() -> None:
    """O-76: NVDA +3% at the close, then -5% after earnings (-2.15% against yesterday). The
    after-hours move is measured from today's close, so the 4% step fires (down), with both
    references on the alert."""
    from newsengine.models import Direction, ReferenceType, Session

    rig = make_rig(start=et(2026, 12, 17, 15, 50))
    price_path(rig, "NVDA", et(2026, 12, 17, 15, 51), [3.0] * 10)  # 15:51 .. 16:00
    after = price_path(rig, "NVDA", et(2026, 12, 17, 16, 30), [-2.15] * 10)
    new = [r.alert for r in after if r.action == "new" and r.alert is not None]
    assert len(new) == 1
    a = new[0]
    assert a.ladder_level == 4 and a.direction is Direction.DOWN
    assert a.session is Session.POST and a.extended
    assert a.reference_type is ReferenceType.SESSION_CLOSE
    assert a.ref_price == 103.0 and a.move_pct is not None and round(a.move_pct, 2) == -5.0
    assert a.prev_close_price == 100.0
    assert a.move_prev_close_pct is not None and round(a.move_prev_close_pct, 2) == -2.15


def test_after_hours_same_direction_step_is_a_new_arm() -> None:
    """O-76: +4.2% fired the 4% step in the day; another +4.5% after the bell (against today's
    close) is a new arm with its own key, not dropped as 'already fired'."""
    from newsengine.models import ReferenceType

    rig = make_rig(start=et(2026, 12, 17, 15, 40))
    price_path(rig, "NVDA", et(2026, 12, 17, 15, 41), [4.2] * 20)  # 15:41 .. 16:00
    day = [r.alert for r in rig.new() if r.alert is not None]
    assert [a.ladder_level for a in day] == [4]
    price_path(rig, "NVDA", et(2026, 12, 17, 16, 30), [9.1] * 10)  # +4.7% vs 104.2
    later = [r.alert for r in rig.new() if r.alert is not None][1:]
    assert len(later) == 1 and later[0].reference_type is ReferenceType.SESSION_CLOSE
    assert later[0].arm == day[0].arm + 1 and later[0].dedupe_key != day[0].dedupe_key


def test_pre_market_alert_keeps_previous_close_reference() -> None:
    from newsengine.models import ReferenceType

    rig = make_rig(start=et(2026, 12, 18, 4, 30))
    price_path(rig, "NVDA", et(2026, 12, 18, 5, 0), [-4.5] * 10)
    new = [r.alert for r in rig.new() if r.alert is not None]
    assert new and all(a.reference_type is ReferenceType.PREV_REGULAR_CLOSE for a in new)
