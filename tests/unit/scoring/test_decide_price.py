"""Decider price rows (ARCH 10.2 P2 ladder row and the 2.5% DIGEST row) [D-06, D-16, O-15]."""

from __future__ import annotations

from datetime import timedelta

from newsengine.config import CorporateAction
from newsengine.models import (
    AlertKind,
    Confidence,
    Corroboration,
    Direction,
    ReasonStatus,
    ReferenceType,
    Session,
    Tier,
)
from newsengine.scoring.decide import Decider, effective_ladder, rearm_below
from tests.fakes.prices import et
from tests.fakes.scenarios import CAL, fake_story_ref, make_rig, settings

T = et(2026, 12, 17, 10, 0)


def test_price_only_interrupts_with_template() -> None:
    rig = make_rig()
    first = rig.poll(T, {"NVDA": 4.3})
    assert first == []  # one poll is not confirmed
    out = rig.poll(T + timedelta(minutes=1), {"NVDA": 4.3})
    (_, held) = out[0]
    assert held.action == "hold"  # O-40 confirm poll
    c = rig.decider.evaluate("NVDA", T + timedelta(minutes=1), rig.states["NVDA"])[0]
    assert c.tier is Tier.INTERRUPT and c.kind is AlertKind.PRICE_ONLY
    assert c.needs_summary is False  # O-15: no Claude call for a price-only alert
    assert c.ladder_level == 4 and c.direction is Direction.UP and c.origin == "ladder"
    (_, res) = rig.poll(T + timedelta(minutes=2), {"NVDA": 4.3})[0]
    assert res.action == "new" and res.alert is not None
    a = res.alert
    assert a.tier is Tier.INTERRUPT and a.kind is AlertKind.PRICE_ONLY
    assert a.reason == "No clear news yet." and a.reason_status is ReasonStatus.NO_CATALYST
    assert a.corroboration is None and a.story_id is None
    assert abs(a.move_pct - 4.3) < 1e-6 and a.ref_price == 100.0


def test_extended_move_labelled_low_confidence() -> None:
    rig = make_rig()
    post = et(2026, 12, 17, 16, 30)
    assert CAL.session_at(post) is Session.POST
    cands = []
    for i in range(5):
        t = post + timedelta(minutes=i)
        rig.poll(t, {"NVDA": 5.0})
        cands = rig.decider.evaluate("NVDA", t, rig.states["NVDA"])
        if i < 3:  # PRE/POST: the two polls must also span 3 minutes
            assert cands == [], i
    (c,) = cands
    assert c.extended is True and c.session is Session.POST
    assert c.confidence is Confidence.LOW


def test_digest_row_at_2_5() -> None:
    rig = make_rig()
    rig.poll(T, {"NVDA": 2.6})
    (_, res) = rig.poll(T + timedelta(minutes=1), {"NVDA": 2.6})[0]
    assert res.action == "new" and res.alert is not None
    assert res.alert.tier is Tier.DIGEST and res.alert.ladder_level == 0
    # the digest row fires once per day and direction
    assert all(r.action == "drop" for _, r in rig.poll(T + timedelta(minutes=2), {"NVDA": 2.7}))


def test_below_digest_row_nothing() -> None:
    rig = make_rig()
    for i in range(3):
        assert rig.poll(T + timedelta(minutes=i), {"NVDA": 2.4}) == []


def test_story_attached_gives_news_and_move() -> None:
    rig = make_rig()
    s = fake_story_ref(
        "NVDA", "s1", T - timedelta(minutes=20), corroboration=Corroboration.CONFIRMED
    )
    rig.poll(T, {"NVDA": 4.5})
    rig.poll(T + timedelta(minutes=1), {"NVDA": 4.5})
    (c,) = rig.decider.evaluate("NVDA", T + timedelta(minutes=1), rig.states["NVDA"], [s])
    assert c.kind is AlertKind.NEWS_AND_MOVE and c.story_id == "s1"
    assert c.needs_summary is True and c.corroboration is Corroboration.CONFIRMED
    # a story last seen more than 60 min ago is not the cause
    old = fake_story_ref("NVDA", "s0", T - timedelta(hours=3))
    (c2,) = rig.decider.evaluate("NVDA", T + timedelta(minutes=1), rig.states["NVDA"], [old])
    assert c2.kind is AlertKind.PRICE_ONLY


def test_news_and_move_is_not_held() -> None:
    rig = make_rig()
    s = fake_story_ref("NVDA", "s1", T - timedelta(minutes=5))
    rig.poll(T, {"NVDA": 4.5}, stories={"NVDA": [s]})
    (_, res) = rig.poll(T + timedelta(minutes=1), {"NVDA": 4.5}, stories={"NVDA": [s]})[0]
    assert res.action == "new" and res.alert is not None
    assert res.alert.kind is AlertKind.NEWS_AND_MOVE and res.alert.story_id == "s1"
    assert res.alert.dedupe_key.startswith("news_and_move|NVDA|ladder:4|up|arm:0|")


def test_highest_confirmed_level_and_reference_type() -> None:
    rig = make_rig()
    rig.poll(T, {"NVDA": -10.5})
    rig.poll(T + timedelta(minutes=1), {"NVDA": -10.5})
    (c,) = rig.decider.evaluate("NVDA", T + timedelta(minutes=1), rig.states["NVDA"])
    assert c.ladder_level == 10 and c.direction is Direction.DOWN
    assert c.reference_type is ReferenceType.PREV_REGULAR_CLOSE and c.ref_time is not None


def test_no_reference_no_candidate() -> None:
    rig = make_rig()
    from tests.fakes.prices import quote

    rig.book.update(quote(105.0, T, ticker="NVDA"))  # no previous close at all
    st = rig.book.state("NVDA", T)
    assert st.move_day is None
    assert rig.decider.evaluate("NVDA", T, st) == []


def test_trigger_pct_moves_first_rung() -> None:
    cfg = settings(price={"trigger_pct": 5.0})
    assert effective_ladder(cfg) == (5.0, 7.0, 10.0)
    assert rearm_below(cfg) == 3.0
    assert effective_ladder(settings()) == (4.0, 7.0, 10.0)
    rig = make_rig(cfg)
    rig.poll(T, {"NVDA": 4.5})
    rig.poll(T + timedelta(minutes=1), {"NVDA": 4.5})
    c = rig.decider.evaluate("NVDA", T + timedelta(minutes=1), rig.states["NVDA"])
    assert [x.tier for x in c] == [Tier.DIGEST]  # 4.5% is below a 5% trigger


def test_corporate_action_adjusts_move() -> None:
    cfg = settings(corporate_actions=[CorporateAction(ticker="NVDA", date="2026-12-17", ratio=10)])
    d = Decider(cfg, CAL)
    rig = make_rig(cfg)
    rig.decider = d
    rig.poll(T, {"NVDA": -90.0})
    out = rig.poll(T + timedelta(minutes=1), {"NVDA": -90.0})
    assert out == []  # 10.0 vs 100/10 = 0%: no alert
