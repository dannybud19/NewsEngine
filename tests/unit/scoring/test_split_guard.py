"""Split and reverse-split sanity guard [O-32, research 08 row 3]."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from newsengine.config import CorporateAction
from newsengine.models import AlertKind, Tier
from newsengine.scoring.split_guard import SplitGuard, near_split_ratio
from tests.fakes.prices import et
from tests.fakes.scenarios import (
    CAL,
    fake_story_ref,
    make_rig,
    price_path,
    price_state,
    settings,
)

T = et(2026, 12, 17, 10, 0)


def test_ten_for_one_split_held() -> None:
    rig = make_rig()
    out = price_path(rig, "NVDA", T, [-90.0] * 6)
    assert out and all(r.action == "hold" for r in out)
    assert all(r.trace[-1] == "split_guard:hold" for r in out)
    assert rig.pushes() == [] and rig.new() == []
    assert "NVDA" in rig.gates.split_holds


def test_forty_percent_without_news_held_then_released_by_second_source() -> None:
    rig = make_rig()
    held = price_path(rig, "NVDA", T, [-42.0] * 3)
    assert [r.action for r in held] == ["hold", "hold"]
    (_, res) = rig.poll(T + timedelta(minutes=3), {"NVDA": -42.0}, second_source=True)[0]
    assert res.action == "new" and res.alert is not None
    assert res.alert.tier is Tier.INTERRUPT and res.alert.ladder_level == 10
    assert "split_guard:release" in res.trace
    assert "NVDA" not in rig.gates.split_holds


def test_corporate_action_override_adjusts_ref() -> None:
    cfg = settings(corporate_actions=[CorporateAction(ticker="NVDA", date="2026-12-17", ratio=10)])
    guard = SplitGuard(cfg)
    assert guard.adjusted_ref("nvda", date(2026, 12, 17), 100.0) == 10.0
    assert guard.adjusted_ref("NVDA", date(2026, 12, 18), 100.0) == 100.0
    rig = make_rig(cfg)
    out = price_path(rig, "NVDA", T, [-90.0, -89.9, -90.1, -90.0])  # 10.0 vs 100 / 10
    assert out == [] and rig.new() == []


def test_real_crash_with_story_passes() -> None:
    rig = make_rig()
    s = fake_story_ref("NVDA", "crash", T - timedelta(minutes=2))
    out = price_path(rig, "NVDA", T, [-45.0] * 2, stories={"NVDA": [s]})
    new = [r for r in out if r.action == "new"]
    assert len(new) == 1 and new[0].alert is not None
    assert new[0].alert.kind is AlertKind.NEWS_AND_MOVE and new[0].alert.tier is Tier.INTERRUPT


def test_split_ratio_detection() -> None:
    assert near_split_ratio(50.0, 100.0)  # 2:1
    assert near_split_ratio(1000.0, 100.0)  # 1:10 reverse
    assert near_split_ratio(33.4, 100.0)  # 3:1 within 3%
    assert not near_split_ratio(95.0, 100.0)
    assert not near_split_ratio(0.0, 100.0)
    guard = SplitGuard(settings())
    st = price_state("NVDA", -50.0, T)
    assert guard.check("NVDA", st, False, False) == "hold"
    assert guard.check("NVDA", st, True, False) == "pass"
    assert guard.check("NVDA", st, False, True) == "release"
    assert guard.check("NVDA", price_state("NVDA", -5.0, T), False, False) == "pass"
    # an explicit reference override is used for the move
    assert guard.check("NVDA", price_state("NVDA", -5.0, T), False, False, ref_price=200.0) == (
        "hold"
    )


def test_bad_corporate_action_ratio() -> None:
    with pytest.raises(ValueError, match="positive"):
        SplitGuard(settings(), [CorporateAction(ticker="NVDA", date="2026-12-17", ratio=0)])
    assert CAL.session_day(T) == date(2026, 12, 17)
