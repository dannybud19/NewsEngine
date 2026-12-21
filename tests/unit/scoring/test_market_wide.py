"""Market-wide grouping: 3+ watched tickers, same direction, within 10 min -> one alert
[O-24, O-40, O-50]."""

from __future__ import annotations

from datetime import timedelta

from newsengine.alerts.presentation import present_group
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


def test_individual_step_still_counts_for_group_exemption_and_cooldown() -> None:
    from tests.fakes.scenarios import bare_gates, price_state, push

    peers: dict[str, PriceState] = {}
    gates = bare_gates(peers=peers)
    push(gates, "GOOGL", T - timedelta(minutes=15))
    apple = push(gates, "AAPL", T - timedelta(minutes=5), move=-4.5)
    assert apple.alert and apple.alert.tier is Tier.INTERRUPT
    peers.update({"AAPL": price_state("AAPL", -8.5, T), "MSFT": price_state("MSFT", -3.5, T)})
    for ticker, state in peers.items():
        gates.observe(ticker, state, T)
    group = push(gates, "NVDA", T, move=-4.2).alert
    assert group and group.kind is AlertKind.MARKET_WIDE
    assert group.hourly_cap_exempt and group.tier is Tier.INTERRUPT
    from tests.fakes.scenarios import settings

    assert group.members == ["NVDA", "AAPL", "MSFT"]
    assert present_group(group, [apple.alert], settings()).members == ["NVDA", "MSFT"]
    rebuilt = bare_gates()
    rebuilt.rebuild_from_alerts(gates.alerts.values(), group.session_day)
    for state_after in (gates, rebuilt):
        assert state_after.last_interrupt["AAPL"] == (group.created_at, group.priority)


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


def test_rebuild_dates_each_member_and_keeps_its_arm() -> None:
    """A stored group row says which members fired, on which arm and when (fix round 8).
    A row from before that was recorded puts every member on today's arm."""
    from newsengine.scoring.gates import AlertGates
    from tests.fakes.scenarios import CAL, DAY

    paths = {"NVDA": [-4.2] * 6, "AAPL": [-3.6, -3.6, -3.6, -4.4, -4.4, -4.4], "MSFT": [-3.4] * 6}
    rig = run_scenario(paths, T)
    [group] = [r.alert for r in rig.new() if r.alert and r.alert.kind is AlertKind.MARKET_WIDE]
    joined = [line for line in group.gate_trace if line.startswith("member joined")]
    assert [line.split()[2:4] for line in joined] == [["NVDA", "arm=0"], ["AAPL", "arm=0"]]
    assert joined[0].endswith(f"at={group.created_at.isoformat()}")
    assert joined[1].split("at=")[1] > joined[0].split("at=")[1]

    def rebuilt(row: object) -> AlertGates:
        gates = AlertGates(rig.cfg, rig.gates.quiet, CAL, rig.clock)
        gates.rebuild_from_alerts([row], DAY, arms={"NVDA": 2, "AAPL": 2, "MSFT": 2})  # type: ignore[list-item]
        return gates

    fired = {tk: lad.fired for tk, lad in rebuilt(group).ladders.items()}
    # O-78 / H1 #26: a founding member without a line keeps the group's first step (H1 rebuild).
    assert fired == {"NVDA": {(4, "down", 0)}, "AAPL": {(4, "down", 0)}, "MSFT": {(4, "down", 0)}}
    older = group.model_copy(
        update={"gate_trace": [t for t in group.gate_trace if not t.startswith("member joined")]}
    )
    fired = {tk: lad.fired for tk, lad in rebuilt(older).ladders.items()}
    assert fired == {tk: {(4, "down", 2)} for tk in ("NVDA", "AAPL", "MSFT")}


def test_rebuild_puts_a_member_step_on_the_arm_its_row_names() -> None:
    """A member's step goes on the arm its ``member joined`` line names, not on the arm
    the ladder has reached when the row is read. Rows are read by creation time, so this
    takes a row read after one that names a later arm (fix round 9, full reviewer)."""
    from datetime import timedelta

    from newsengine.scoring.gates import AlertGates
    from tests.fakes.scenarios import CAL, DAY

    paths = {"NVDA": [-4.2] * 6, "AAPL": [-3.6, -3.6, -3.6, -4.4, -4.4, -4.4], "MSFT": [-3.4] * 6}
    rig = run_scenario(paths, T)
    [group] = [r.alert for r in rig.new() if r.alert and r.alert.kind is AlertKind.MARKET_WIDE]
    assert group.window_start is not None
    later_arm = group.model_copy(
        update={
            "id": "al_other",
            "created_at": group.created_at - timedelta(milliseconds=5),
            "window_start": group.window_start - timedelta(minutes=30),
            "gate_trace": [t.replace("NVDA arm=0", "NVDA arm=3") for t in group.gate_trace],
        }
    )
    gates = AlertGates(rig.cfg, rig.gates.quiet, CAL, rig.clock)
    gates.rebuild_from_alerts([later_arm, group], DAY)
    lad = gates.ladders["NVDA"]
    assert lad.arm == 3
    assert lad.fired == {(4, "down", 0), (4, "down", 3)}
    assert lad.alert_ids == {(4, "down", 0): group.id, (4, "down", 3): "al_other"}


def test_rebuild_is_a_union_with_what_the_gates_hold() -> None:
    """A rebuild on the same day (Mongo recovery) never forgets a step the running gates
    fired, even when the stored rows given to it do not have it (fix round 8)."""
    from tests.fakes.scenarios import DAY

    rig = run_scenario({"NVDA": [-4.6] * 4, "AAPL": [-7.5] * 4, "MSFT": [0.0] * 4}, T)
    before = {tk: set(lad.fired) for tk, lad in rig.gates.ladders.items()}
    assert before["NVDA"] == {(4, "down", 0)} and (7, "down", 0) in before["AAPL"]
    ids = {tk: dict(lad.alert_ids) for tk, lad in rig.gates.ladders.items()}
    rig.gates.rebuild_from_alerts([], DAY)
    assert {tk: lad.fired for tk, lad in rig.gates.ladders.items()} == before
    assert {tk: lad.alert_ids for tk, lad in rig.gates.ladders.items()} == ids


def test_rebuild_keeps_a_stored_step_in_force_on_a_raised_arm() -> None:
    """A ticker that started with unknown history is on a raised arm. A stored alert
    found for it later, with no reset after it, is still in force on that arm: the same
    move must not alert again under a new id (fix round 8)."""
    from newsengine.scoring.gates import UNRECONCILED_ARM_BASE
    from tests.fakes.scenarios import DAY

    rig = run_scenario({"NVDA": [-4.6] * 4, "AAPL": [0.0] * 4, "MSFT": [0.0] * 4}, T)
    [stored] = [r.alert for r in rig.new() if r.alert]
    for restart in (1, 2):
        rig = run_scenario({"NVDA": [0.0], "AAPL": [0.0], "MSFT": [0.0]}, T, rig=None)
        rig.gates.resets.clear()  # nothing is known to have ended the stored step
        rig.gates.raise_arm("NVDA", UNRECONCILED_ARM_BASE * restart, T)
        rig.gates.rebuild_from_alerts([stored], DAY)
        lad = rig.gates.ladders["NVDA"]
        assert lad.arm == UNRECONCILED_ARM_BASE * restart
        assert (4, "down", lad.arm) in lad.fired and lad.alert_ids[
            (4, "down", lad.arm)
        ] == stored.id


def test_three_percent_trigger_same_poll_keeps_both_pushes() -> None:
    """The 4% alert already covers AAPL's first crossing. Only its peers need listing."""
    from tests.fakes.scenarios import settings

    cfg = settings()
    cfg.price.trigger_pct = 3.0
    rig = run_scenario(
        {"AAPL": [-4.3] * 6, "MSFT": [-3.3] * 6, "GOOGL": [-3.3] * 6, "NVDA": [0.1] * 6},
        T,
        cfg=cfg,
    )
    pushes = [p.alert for p in rig.pushes() if p.alert]
    own, group = pushes
    assert own.kind is AlertKind.PRICE_ONLY and own.tickers == ["AAPL"] and own.ladder_level == 4
    assert group.kind is AlertKind.MARKET_WIDE and group.members == ["MSFT", "AAPL", "GOOGL"]
    assert present_group(group, pushes, cfg).members == ["MSFT", "GOOGL"]
    assert len(rig.gates.interrupts) == 2


def test_three_percent_trigger_member_climbing_to_four_keeps_both_escalations() -> None:
    """A 3% group does not spend the later 4% or 7% steps [O-40, O-49]."""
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
        (AlertKind.PRICE_ONLY, 4),
        (AlertKind.PRICE_ONLY, 7),
    ]
    assert pushes[1].tickers == pushes[2].tickers == ["AAPL"]
    assert set(pushes[0].members) == {"AAPL", "MSFT", "GOOGL"}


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


def test_group_from_before_the_bell_does_not_absorb_an_after_hours_move() -> None:
    """Review round 1, finding 4 [O-76]. NVDA, AAPL and MSFT form a group at 15:5x ET
    against the previous close. At 16:0x GOOGL, flat all day (close 101), jumps to 105.50:
    +4.46% against today's close while the other three are flat after the bell. That is
    GOOGL's own after-hours alert with the session-close reference, not a silent member
    of the old previous-close group."""
    from newsengine.models import ReferenceType

    start = et(2026, 12, 17, 15, 55)
    rig = run_scenario(
        {
            "NVDA": [4.5] * 12,
            "AAPL": [4.5] * 12,
            "MSFT": [4.5] * 12,
            "GOOGL": [1.0] * 6 + [5.5] * 6,  # 15:55 .. 16:00 at 101, then 105.50
        },
        start,
    )
    made = [r.alert for r in rig.new() if r.alert]
    group = next(a for a in made if a.kind is AlertKind.MARKET_WIDE)
    assert group.reference_type is ReferenceType.PREV_REGULAR_CLOSE
    assert group.created_at < et(2026, 12, 17, 16, 0)
    assert set(group.members) == {"NVDA", "AAPL", "MSFT"}  # GOOGL never joined it
    googl = [(t, r) for tk, t, r in rig.results if tk == "GOOGL" and r.alert is not None]
    assert [r.action for _, r in googl if r.action in ("new", "update")] == ["new"]
    own = next(r.alert for _, r in googl if r.action == "new")
    assert own is not None and own.kind is AlertKind.PRICE_ONLY and own.tickers == ["GOOGL"]
    assert own.reference_type is ReferenceType.SESSION_CLOSE and own.ladder_level == 4
    assert own.ref_price == 101.0 and own.move_pct is not None
    assert round(own.move_pct, 2) == 4.46
    assert own.created_at - group.created_at <= timedelta(minutes=10)  # inside the old window


def test_peers_on_another_reference_do_not_make_a_group() -> None:
    """A peer still measured from the previous close is not a peer of an after-hours move
    measured from today's close [O-76]."""
    from newsengine.models import ReferenceType
    from tests.fakes.scenarios import bare_gates, price_state

    now = et(2026, 12, 17, 16, 5)
    peers = {
        "AAPL": price_state("AAPL", 4.5, now),
        "MSFT": price_state("MSFT", 4.5, now),
    }
    g = bare_gates(peers=peers)
    for tk, st in peers.items():
        g.observe(tk, st, now)
    assert g._peers_with("NVDA", Direction.UP, now) == ["AAPL", "MSFT"]
    assert g._peers_with("NVDA", Direction.UP, now, ReferenceType.PREV_REGULAR_CLOSE) == [
        "AAPL",
        "MSFT",
    ]
    assert g._peers_with("NVDA", Direction.UP, now, ReferenceType.SESSION_CLOSE) == []


def test_late_group_respects_live_reference_and_first_bell_switch() -> None:
    from dataclasses import replace

    from newsengine.models import ReferenceType
    from tests.fakes.scenarios import bare_gates, price_state

    rig = run_scenario(dict.fromkeys(("AAPL", "NVDA", "MSFT"), [4.5] * 4), T)
    [group] = [r.alert for r in rig.pushes() if r.alert]
    gates = bare_gates()
    gates.rebuild_from_alerts([], group.session_day)
    now = et(2026, 12, 17, 16, 5)
    after = replace(price_state("AAPL", 4.5, now), reference_type=ReferenceType.SESSION_CLOSE)
    gates.observe("AAPL", after, now)
    gates.recover_group(group)
    apple = gates.ladders["AAPL"]
    assert apple.ref_type == ReferenceType.SESSION_CLOSE.value
    assert apple.arm == 0 and not apple.fired
    # NVDA has no live reference yet. Its first live switch must still rearm.
    assert gates.observe("NVDA", replace(after, ticker="NVDA"), now)
    assert gates.ladders["NVDA"].arm == 1


def test_late_group_cannot_reserve_a_future_cycle() -> None:
    from tests.fakes.scenarios import bare_gates, price_state

    paths = dict.fromkeys(("AAPL", "NVDA"), [4.5] * 4 + [0.0] * 4 + [4.5] * 4)
    paths["MSFT"] = [0.0] * 8 + [4.5] * 4
    rig = run_scenario(paths, T)
    [group] = [r.alert for r in rig.new() if r.alert and r.alert.kind is AlertKind.MARKET_WIDE]
    # The earlier reset already drained to Mongo, now unreachable. Apple
    # started polling before the group copy loaded. NVDA has no live state.
    gates = bare_gates()
    gates.rebuild_from_alerts([], group.session_day)
    now = T + timedelta(hours=1)
    gates.observe("AAPL", price_state("AAPL", -4.5, now), now)
    gates.recover_group(group)
    apple = gates.ladders["AAPL"]
    assert apple.arm == 0 and not apple.fired
    nvda = gates.ladders["NVDA"]
    assert nvda.arm == 1 and nvda.alert_ids[4, "up", 1] == group.id
