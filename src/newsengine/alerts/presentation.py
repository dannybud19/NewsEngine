"""O-71(f): project market-wide rows for a single delivery, never for the gates."""

import json
import re
from collections.abc import Iterable
from datetime import datetime

from newsengine.config import Settings
from newsengine.models import Alert, AlertKind, Direction, ReferenceType, Tier
from newsengine.scoring.candidates import direction_of, level_int
from newsengine.scoring.gates import OBSERVATION_CROSSING, original_peer_arms
from newsengine.wording import NO_LIVE_PRICE, leads_with_news, move_text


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
    arms = original_peer_arms(group)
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


def lead_text(a: Alert) -> str | None:
    """The move in words when ``move_pct`` alone would mislead: the reaction since the news
    first, or no number on a dead price [O-84]. None: show ``move_pct``.

    A price step is about the day's move, so it always leads with that one. Presentation
    only: ``Alert.direction`` is in the dedupe key and stays as it is."""
    if a.price_stale:
        return NO_LIVE_PRICE
    day = a.move_pct
    if a.reference_type is ReferenceType.SESSION_CLOSE:  # "today" is against the day before
        day = a.move_prev_close_pct
    early = a.kind is AlertKind.EARLY_MOVE
    if a.ladder_level is None and leads_with_news(day, a.move_since_news_pct, early_move=early):
        return move_text(day, a.move_since_news_pct, early_move=early)
    return None


_GRADE = re.compile(r"^(?:Likely cause|Possible cause \((\d+) outlets?\)): ")


def reason_parts(a: Alert) -> tuple[str, int | None]:
    """The headline without the grade in front of it, and how many outlets carry it, so that a
    page can set the grade on its own line [O-99]. A reason that is not ``grade: headline``
    ("No clear cause yet.", say) comes back whole. The grade itself is ``Alert.cause``: whoever
    shows the headline alone has to show that beside it."""
    found = _GRADE.match(a.reason)
    text = a.reason[found.end() :] if found else a.reason
    if found and found.group(1):
        return text, int(found.group(1))
    if a.kind is AlertKind.MARKET_WIDE:
        return text, None
    return text, len({s.outlet for s in a.sources if s.outlet}) or None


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
