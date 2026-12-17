"""Property tests over random price paths (hypothesis) [D-06, O-13, O-51]."""

from __future__ import annotations

from collections import Counter

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from newsengine.models import AlertKind, Tier
from tests.fakes.prices import et
from tests.fakes.scenarios import run_scenario
from tests.fakes.scenarios import settings as make_settings

T = et(2026, 12, 17, 9, 31)  # 14:31 London: regular session inside the work window
moves = st.floats(min_value=-12.0, max_value=12.0, allow_nan=False).map(lambda x: round(x, 2))
paths = st.lists(moves, min_size=3, max_size=60)


def interrupts(path: list[float], trigger: float) -> int:
    cfg = make_settings(price={"trigger_pct": trigger})
    rig = run_scenario({"NVDA": path}, T, cfg=cfg)
    return len(rig.pushes())


@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(path=paths, pair=st.sampled_from([(4.0, 5.0), (4.0, 6.0), (5.0, 8.0), (3.0, 4.0)]))
def test_higher_trigger_never_more_alerts(path: list[float], pair: tuple[float, float]) -> None:
    low, high = pair
    assert interrupts(path, high) <= interrupts(path, low)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    nvda=paths,
    aapl=paths,
    msft=paths,
)
def test_no_double_push_per_ladder_level(
    nvda: list[float], aapl: list[float], msft: list[float]
) -> None:
    rig = run_scenario({"NVDA": nvda, "AAPL": aapl, "MSFT": msft}, T)
    new = [r.alert for r in rig.new() if r.alert is not None]
    # the dedupe key is unique across everything the gates created
    keys = [a.dedupe_key for a in new]
    assert len(keys) == len(set(keys))
    # at most one push per (ticker, ladder level, direction, arm) within the session day
    pushed = Counter(
        (a.tickers[0], a.ladder_level, a.direction, a.arm)
        for a in new
        if a.tier is Tier.INTERRUPT and a.kind is not AlertKind.MARKET_WIDE
    )
    assert all(n == 1 for n in pushed.values())
