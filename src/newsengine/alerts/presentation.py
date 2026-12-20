"""O-71(f): project market-wide rows for a single delivery, never for the gates."""

import json
from collections.abc import Iterable
from datetime import datetime

from newsengine.config import Settings
from newsengine.models import Alert, AlertKind, Direction, Tier
from newsengine.scoring.candidates import direction_of, level_int
from newsengine.scoring.gates import OBSERVATION_CROSSING

_PEER_ARMS = "presentation:peer_arms="


def record_peer_arms(group: Alert, arms: dict[str, int]) -> None:
    """A later update or wake must compare against the original crossings."""
    if any(arms.values()):
        group.gate_trace.append(_PEER_ARMS + json.dumps(arms, sort_keys=True))


def _original_arms(group: Alert) -> dict[str, int]:
    # A later join has already passed the fired-step check, so it cannot
    # duplicate a previous individual crossing. The original trace already
    # identifies the founding members when all their arms are zero.
    for tag in reversed(group.gate_trace):
        if tag.startswith(_PEER_ARMS):
            arms: dict[str, int] = json.loads(tag.removeprefix(_PEER_ARMS))
            return arms
        if tag.startswith("market_wide:"):
            return dict.fromkeys(tag.removeprefix("market_wide:").split("+"), 0)
    return dict.fromkeys(group.members, 0)


def _displayed_crossing(row: Alert, first: int) -> tuple[int, datetime, bool]:
    """Return the displayed move's arm, time and whether it climbed from the first rung."""
    for tag in reversed(row.gate_trace):
        if tag.startswith(OBSERVATION_CROSSING):
            arm, at, prior = json.loads(tag.removeprefix(OBSERVATION_CROSSING))
            return arm, datetime.fromisoformat(at), prior
        if tag.startswith("observation:arm="):
            # Earlier traces identify the cycle but cannot prove a direct jump.
            return int(tag.removeprefix("observation:arm=")), row.created_at, True
    prior = any(tag.startswith(f"decide:ladder {first}% ") for tag in row.gate_trace)
    return row.arm, row.created_at, prior


def present_group(group: Alert, delivered: Iterable[Alert], cfg: Settings) -> Alert:
    """Keep the individual move and its headline. Only shorten the group copy."""
    if group.kind is not AlertKind.MARKET_WIDE or not group.members:
        return group
    first = level_int(cfg.price.trigger_pct)
    arms = _original_arms(group)
    covered = set()
    for row in delivered:
        if (
            row.ladder_level is None
            or row.session_day != group.session_day
            # A restart can lose the bell print even when both closes
            # are identical. Compare the peer's own two prices, since the
            # group's reference price belongs to its leader.
            or (
                row.reference_type != group.reference_type and row.ref_price != row.prev_close_price
            )
            or direction_of(row.move_pct) != group.direction
        ):
            continue
        arm, at, prior = _displayed_crossing(row, first)
        if arms.get(row.tickers[0]) != arm:
            continue
        # BSON truncates group timestamps to milliseconds. Traces retain
        # microseconds, so compare at the same precision after a reload.
        at = at.replace(microsecond=at.microsecond // 1000 * 1000)
        # A direct jump over the first rung includes that crossing. A later
        # escalation (including an in-place deferred upgrade) does not.
        if row.ladder_level == first or (
            first < row.ladder_level < cfg.alerts.hourly_cap_exempt_ladder_pct
            and at <= group.created_at
            and not prior
        ):
            covered.add(row.tickers[0])
    leader, *peers = group.members
    members = [leader, *(ticker for ticker in peers if ticker not in covered)]
    if members == group.members:
        return group
    assert group.direction is not None
    prefix = group_label(len(group.members), len(members))
    reason = f"{prefix}: {', '.join(members)} {group.direction.value}."
    return group.model_copy(update={"tickers": members, "members": members, "reason": reason})


def group_label(total: int, shown: int) -> str:
    if total == shown:
        return "Market-wide move"
    return f"Market-wide move ({total} movers, {total - shown} shown separately)"


# The event log doubles as a recovery source when a store is empty. Only
# projected events need to carry the original fields for lossless replay.
_ORIGINAL = "presentation:original_group="
_DIRECTION = "presentation:original_direction="


def present_direction(row: Alert) -> Alert:
    """A larger deferred reversal updates the move, not the fired step."""
    if row.deferred and row.direction and row.move_pct:
        direction = direction_of(row.move_pct)
        if direction != row.direction:
            return row.model_copy(update={"direction": direction})
    return row


def present_event(row: Alert, delivered: Iterable[Alert], cfg: Settings) -> Alert:
    if row.kind is AlertKind.MARKET_WIDE and row.tier is Tier.INTERRUPT:
        shown = present_group(row, delivered, cfg)
        if shown is not row:
            original = json.dumps([row.members, row.reason])
            shown.gate_trace = [*row.gate_trace, _ORIGINAL + original]
        return shown
    shown = present_direction(row)
    if shown is not row and row.direction:
        shown.gate_trace = [*row.gate_trace, _DIRECTION + row.direction.value]
    return shown


def original_alert(row: Alert) -> Alert:
    if row.gate_trace and row.gate_trace[-1].startswith(_DIRECTION):
        row.direction = Direction(row.gate_trace.pop().removeprefix(_DIRECTION))
    elif (
        row.kind is AlertKind.MARKET_WIDE
        and row.gate_trace
        and row.gate_trace[-1].startswith(_ORIGINAL)
    ):
        members, reason = json.loads(row.gate_trace.pop().removeprefix(_ORIGINAL))
        row.tickers = row.members = members
        row.reason = reason
    return row
