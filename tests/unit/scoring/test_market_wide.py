"""Market-wide grouping: 3+ watched tickers, same direction, within 10 min -> one alert
[O-24, O-40, O-50]."""

from __future__ import annotations

from newsengine.models import AlertKind, Direction, Tier
from tests.fakes.prices import et
from tests.fakes.scenarios import run_scenario

T = et(2026, 12, 17, 10, 0)  # 15:00 London


def test_four_ticker_selloff_one_push() -> None:
    rig = run_scenario(
        {
            "NVDA": [-3.2, -4.5, -4.5, -4.6, -4.6, -4.6, -4.6, -4.6, -4.6, -4.6, -4.6],
            "AAPL": [-3.1, -3.3, -4.5, -4.5, -4.5, -4.5, -4.5, -4.5, -4.5, -4.5, -4.5],
            "MSFT": [-3.0, -3.5, -3.8, -3.9, -4.5, -4.5, -4.5, -4.5, -4.5, -4.5, -4.5],
            "AMZN": [-3.1, -3.2, -3.4, -3.5, -3.6, -3.8, -3.9, -3.9, -4.5, -4.5, -4.5],
            "GOOGL": [0.1] * 11,
        },
        T,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert len(pushes) == 1
    mw = pushes[0]
    assert mw.kind is AlertKind.MARKET_WIDE and mw.direction is Direction.DOWN
    assert mw.tier is Tier.INTERRUPT
    assert set(mw.members) == {"NVDA", "AAPL", "MSFT", "AMZN"}
    assert mw.members[0] == "NVDA"  # the leader is listed first
    updates = [(tk, r) for tk, _, r in rig.results if r.action == "update"]
    assert {tk for tk, _ in updates} == {"AAPL", "MSFT", "AMZN"}
    assert all(r.alert is not None and r.alert.id == mw.id for _, r in updates)
    assert len(rig.gates.interrupts) == 1  # the group counts once against the budget


def test_two_movers_are_individual() -> None:
    rig = run_scenario(
        {
            "NVDA": [-4.5] * 5,
            "AAPL": [-4.5] * 5,
            "MSFT": [0.2] * 5,
            "AMZN": [-0.4] * 5,
            "GOOGL": [0.0] * 5,
        },
        T,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert sorted(a.tickers[0] for a in pushes) == ["AAPL", "NVDA"]
    assert all(a.kind is AlertKind.PRICE_ONLY for a in pushes)


def test_peers_at_three_quarters_trigger_count() -> None:
    rig = run_scenario(
        {"NVDA": [-4.2] * 4, "AAPL": [-3.2] * 4, "MSFT": [-3.1] * 4, "AMZN": [0.0] * 4},
        T,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert len(pushes) == 1 and pushes[0].kind is AlertKind.MARKET_WIDE
    assert set(pushes[0].members) == {"NVDA", "AAPL", "MSFT"}


def test_peers_below_three_quarters_do_not_count() -> None:
    rig = run_scenario({"NVDA": [-4.2] * 4, "AAPL": [-3.2] * 4, "MSFT": [-2.9] * 4}, T)
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert [a.kind for a in pushes] == [AlertKind.PRICE_ONLY]


def test_opposite_direction_peers_do_not_count() -> None:
    rig = run_scenario({"NVDA": [-4.2] * 4, "AAPL": [3.6] * 4, "MSFT": [3.5] * 4}, T)
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert [a.kind for a in pushes] == [AlertKind.PRICE_ONLY]


def test_window_10_minutes() -> None:
    quiet = [0.0] * 11
    rig = run_scenario(
        {
            "NVDA": [-4.5] * 15,
            "AAPL": [-4.5] * 15,
            "MSFT": [*quiet, -4.5, -4.5, -4.5, -4.5],  # crosses at +11 min
        },
        T,
    )
    msft = [r.alert for tk, _, r in rig.results if tk == "MSFT" and r.alert and r.action == "new"]
    assert len(msft) == 1 and msft[0].kind is AlertKind.PRICE_ONLY  # not grouped
    assert all(r.alert.kind is not AlertKind.MARKET_WIDE for r in rig.new() if r.alert is not None)


def test_restart_after_group_does_not_regroup() -> None:
    """O-41: a restart while the sell-off persists must not push a second group alert."""
    from datetime import timedelta

    from newsengine.scoring.decide import Decider
    from newsengine.scoring.gates import AlertGates
    from tests.fakes.scenarios import CAL, DAY

    paths = {"NVDA": [-4.2] * 4, "AAPL": [-3.6] * 4, "MSFT": [-3.4] * 4}
    rig = run_scenario(paths, T)
    stored = [r.alert for r in rig.new() if r.alert]
    assert [a.kind for a in stored if a.tier is Tier.INTERRUPT] == [AlertKind.MARKET_WIDE]
    rig.gates = AlertGates(rig.cfg, rig.gates.quiet, CAL, rig.clock, peers=lambda: dict(rig.states))
    rig.gates.rebuild_from_alerts(stored, DAY)
    rig.decider = Decider(rig.cfg, CAL)
    later = T + timedelta(minutes=30)  # past the 10 min window
    run_scenario({"NVDA": [-4.4] * 4, "AAPL": [-4.3] * 4, "MSFT": [-4.2] * 4}, later, rig=rig)
    assert len(rig.pushes()) == 1
