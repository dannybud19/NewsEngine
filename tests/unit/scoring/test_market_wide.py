"""Market-wide grouping: 3+ watched tickers, same direction, within 10 min -> one alert
[O-24, O-40, O-50]."""

from __future__ import annotations

from datetime import timedelta

from newsengine.models import AlertKind, Direction, Tier
from newsengine.prices.book import PriceState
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


def test_member_still_gets_its_own_seven_and_ten() -> None:
    """Review #18 item 1: joining or leading a group suppresses only the 4% step."""
    rig = run_scenario(
        {
            "NVDA": [-4.6, -4.6, -4.6, -4.6, -7.5, -7.5, -7.5, -10.5, -10.5, -10.5],
            "AAPL": [-3.5] * 10,
            "MSFT": [-3.5] * 10,
        },
        T,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert [(a.kind, a.ladder_level) for a in pushes] == [
        (AlertKind.MARKET_WIDE, None),
        (AlertKind.PRICE_ONLY, 7),
        (AlertKind.PRICE_ONLY, 10),
    ]
    assert all(a.tickers == ["NVDA"] for a in pushes[1:])


def test_joined_member_still_gets_its_own_seven() -> None:
    rig = run_scenario(
        {
            "NVDA": [-4.6] * 12,
            "AAPL": [-3.5, -3.5, -3.5, -3.5, -4.5, -4.5, -4.5, -7.6, -7.6, -7.6, -7.6, -7.6],
            "MSFT": [-3.5] * 12,
        },
        T,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert [(a.kind, a.tickers[0] if a.kind is AlertKind.PRICE_ONLY else None) for a in pushes] == [
        (AlertKind.MARKET_WIDE, None),
        (AlertKind.PRICE_ONLY, "AAPL"),
    ]
    assert pushes[1].ladder_level == 7
    assert any(tk == "AAPL" and r.action == "update" for tk, _, r in rig.results)


def test_market_wide_exempt_when_a_member_moved_seven() -> None:
    """Review #18 item 2: the cap exemption looks at the biggest member move, any origin."""
    from tests.fakes.scenarios import bare_gates, price_state, push

    peers: dict[str, PriceState] = {}
    g = bare_gates(peers=peers)
    push(g, "AMZN", T - timedelta(minutes=20), move=4.2)  # spend the hourly cap
    push(g, "GOOGL", T - timedelta(minutes=15), move=4.2)
    peers.update({"AAPL": price_state("AAPL", -8.5, T), "MSFT": price_state("MSFT", -3.5, T)})
    for tk, st in peers.items():
        g.observe(tk, st, T)
    res = push(g, "NVDA", T, move=-4.2)
    assert res.alert is not None and res.alert.kind is AlertKind.MARKET_WIDE
    assert res.alert.tier is Tier.INTERRUPT and res.alert.hourly_cap_exempt


def test_market_wide_not_exempt_when_members_small() -> None:
    from tests.fakes.scenarios import bare_gates, price_state, push

    peers: dict[str, PriceState] = {}
    g = bare_gates(peers=peers)
    push(g, "AMZN", T - timedelta(minutes=20), move=4.2)  # spend the hourly cap
    push(g, "GOOGL", T - timedelta(minutes=15), move=4.2)
    peers.update({"AAPL": price_state("AAPL", -3.6, T), "MSFT": price_state("MSFT", -3.5, T)})
    for tk, st in peers.items():
        g.observe(tk, st, T)
    res = push(g, "NVDA", T, move=-4.2)
    assert res.alert is not None and res.alert.kind is AlertKind.MARKET_WIDE
    assert res.alert.tier is Tier.DIGEST_PRIORITY


def test_three_percent_trigger_member_gets_no_own_same_step_alert() -> None:
    """O-71(f): at a 3% trigger AAPL (-4.3%, the 4% rung) and MSFT/GOOGL (-3.3%) sell off in
    the same poll. Before the fix AAPL pushed its own 4% price-only alert AND was listed in the
    market-wide alert. Every rung below the 7% escalation step is covered by the group."""
    from tests.fakes.scenarios import settings

    cfg = settings()
    cfg.price.trigger_pct = 3.0
    rig = run_scenario(
        {"AAPL": [-4.3] * 6, "MSFT": [-3.3] * 6, "GOOGL": [-3.3] * 6, "NVDA": [0.1] * 6},
        T,
        cfg=cfg,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert [a.kind for a in pushes] == [AlertKind.MARKET_WIDE]
    assert set(pushes[0].members) == {"AAPL", "MSFT", "GOOGL"}
    assert len(rig.gates.interrupts) == 1


def test_three_percent_trigger_member_climbing_to_four_stays_grouped() -> None:
    """O-71(f): a member that joined at 3% and climbs to the 4% rung inside the group is still
    covered by the group (no own sub-7% alert); its 7% step still pushes [O-40, O-49]."""
    from tests.fakes.scenarios import settings

    cfg = settings()
    cfg.price.trigger_pct = 3.0
    rig = run_scenario(
        {
            "AAPL": [-3.3] * 4 + [-4.4] * 4 + [-7.4] * 4,
            "MSFT": [-3.3] * 12,
            "GOOGL": [-3.3] * 12,
        },
        T,
        cfg=cfg,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    assert [(a.kind, a.ladder_level) for a in pushes] == [
        (AlertKind.MARKET_WIDE, None),
        (AlertKind.PRICE_ONLY, 7),
    ]
    assert pushes[1].tickers == ["AAPL"]


def test_default_trigger_same_poll_no_double_alert_any_order() -> None:
    """O-71(f) at the default 4% trigger: three tickers past 4% in the same poll give one
    market-wide push whichever ticker the poll evaluates first (no member pushes alone)."""
    paths = {"AAPL": [-4.3] * 6, "MSFT": [-4.1] * 6, "GOOGL": [-4.2] * 6, "NVDA": [0.1] * 6}
    for order in (list(paths), list(reversed(paths))):
        rig = run_scenario({tk: paths[tk] for tk in order}, T)
        pushes = [p.alert for p in rig.pushes() if p.alert]
        assert [a.kind for a in pushes] == [AlertKind.MARKET_WIDE]
        assert set(pushes[0].members) == {"AAPL", "MSFT", "GOOGL"}


def test_default_trigger_seven_percent_member_keeps_its_own_step() -> None:
    """At 4%, a ticker already at 7% in the same poll pushes its own 7% step (an escalation,
    O-49) and is listed in the group for the 4% step; it never gets a second 4% alert."""
    rig = run_scenario({"AAPL": [-7.5] * 6, "MSFT": [-4.2] * 6, "GOOGL": [-4.2] * 6}, T)
    pushes = [p.alert for p in rig.pushes() if p.alert]
    kinds = sorted((a.kind.value, a.ladder_level) for a in pushes)
    assert kinds == [("market_wide", None), ("price_only", 7)]
