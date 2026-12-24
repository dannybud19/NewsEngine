"""Alert gates: the state machine between a candidate and a pushed alert (ARCH 10.3)
[O-13, O-24, O-32, O-38, O-40, O-41, O-47, O-49, O-50, O-51].

Order (each gate can stop the candidate or lower its tier)::

    ladder state   a ladder level already fired in this arm -> drop (or update when a story
                   now attaches to a price-only alert); the 2.5% DIGEST row fires once per day
                   and direction, and never after a ladder step in that direction
    split guard    >= 40% with no story, or a price step at a split-like ratio -> hold until
                   a 2nd source confirms [O-32]
    provisional    price-only candidates wait while the reference close is provisional [O-50]
    price hold     a confirmed price_only candidate waits ``price_only_hold_polls`` more poll
                   [O-40]; then the peer check: 2+ other watched tickers past 0.75 x trigger,
                   same direction, crossed within 10 min -> one market_wide alert (later
                   members update it) [O-24, O-50]. Groups cover the first rung only.
                   A later step can still push per ticker [O-40, O-49, O-71(f)]
    one per story  a story alerts once per tier; one DIGEST -> INTERRUPT upgrade; a ladder
                   step above the story's last pushed step may push again; a digested story
                   needs one more ladder step [O-41]
    window         outside UK work hours (O-47), and not in ``quiet_hours_breakthrough`` or
                   above ``quiet_breakthrough_pct`` -> DIGEST_PRIORITY, deferred [D-17, O-01]
    cooldown       an interrupt for this ticker < 60 min ago at the same or higher priority
                   -> DIGEST_PRIORITY; ladder escalations (7%, 10%) and confirmed critical
                   news (P6b) bypass it [O-24, O-49]
    budget         >= 2 interrupts in the last hour or >= 6 today -> DIGEST_PRIORITY; ladder
                   steps >= 7% and confirmed critical news are exempt from both [O-40, O-49]
    dedupe         a dedupe key already seen -> drop; ``submit`` also asks
                   ``Store.add_alert`` (the store-level backstop) [O-38]
    record         ladder levels, arm counter, story state, budget counters

Re-arming (O-51): ``observe(ticker, state, now)`` must be called on every poll. When
abs(move_day) falls below ``rearm_below_pct`` (3%) after a ladder step fired, the ticker's arm
counter goes up, so the next 4% is a new alert with a new dedupe key. The arm also goes up
when the reference switches to today's close after the bell, so after-hours steps are new
alerts measured from that close [O-76].

Gate state is per session day (04:00 ET reset); story state survives the reset (O-52). It is
snapshotted with ``state_snapshot``/``restore`` and rebuilt on start from today's stored alerts
with ``rebuild_from_alerts`` (ARCH 3.2 step 2), so a crash between publish and snapshot cannot
re-alert [O-38, O-41].
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal

from newsengine.clock import Clock
from newsengine.config import Settings
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.market.quiet import QuietHours
from newsengine.models import (
    Alert,
    AlertKind,
    Corroboration,
    Direction,
    IngestState,
    ReasonStatus,
    ReferenceType,
    Tier,
    sha1_hex,
)
from newsengine.prices.book import PriceState
from newsengine.scoring.candidates import (
    DIGEST_ROW_LEVEL,
    PRIORITY_P2,
    AlertCandidate,
    direction_of,
    level_int,
)
from newsengine.scoring.cause import better
from newsengine.scoring.decide import effective_ladder, rearm_below
from newsengine.scoring.split_guard import SplitGuard, near_split_ratio
from newsengine.store.base import AlertKeyConflict, Store
from newsengine.taxonomy import CRITICAL_TYPES

log = get_logger(__name__)

GateAction = Literal["new", "update", "hold", "drop"]
PeersFn = Callable[[], dict[str, PriceState]]

NO_CLEAR_NEWS_TEXT = "No clear news yet."  # same text as alerts.composer [O-15]
TIER_RANK: dict[Tier, int] = {
    Tier.AMBIENT: 0,
    Tier.DIGEST: 1,
    Tier.DIGEST_PRIORITY: 2,
    Tier.INTERRUPT: 3,
}
HOLD_MAX_GAP = timedelta(minutes=10)  # a held poll older than this does not count as "previous"
SNAPSHOT_VERSION = 1
# Arms count re-arms (a handful a day). A ticker started without its stored history is
# raised above this, so its new alerts cannot take the key of an alert Mongo already holds.
UNRECONCILED_ARM_BASE = 1000
OBSERVATION_CROSSING = "observation:crossing="
ARMS_KEY = "gates:arms"  # IngestState row holding today's arm counters
STORY_REBUILD_LOOKBACK = timedelta(hours=24)
NEWS_CONDITIONS = frozenset({AlertKind.EARLY_MOVE, AlertKind.CRITICAL_NEWS})  # O-66
DIGEST_DELIVERED = "digest"  # Alert.delivered key the digest builder stamps (P6b)


@dataclass
class GateResult:
    action: GateAction
    alert: Alert | None
    trace: list[str]
    deferred_update: bool = False
    group_join: bool = False
    story_attachment: bool = False
    cause_changed: bool = False  # another story is named now: write the reason again


SAME_CLOSE = 0.001  # two readings of one close, as a fraction
TOLD_LOOKBACK = timedelta(days=4)  # a Friday move in the Monday digest
STORY_KEEP = timedelta(days=7)  # then a closed, delivered story alert is forgotten
CAUSE_WINDOW = timedelta(hours=2)  # after the alert, a better cause may still replace [O-81]
_CAUSE_REPLACED = "cause replaced "  # trace: the id of the story that was named before


def _stories_told(alert: Alert) -> list[str]:
    """The stories a price step has named: today's and the one it replaced. Neither may push
    again for the same move, also after a restart."""
    old = [x.split()[2] for x in alert.gate_trace if x.startswith(_CAUSE_REPLACED)]
    return [s for s in (*old, alert.story_id) if s]


_JOIN_ARM = "group:join_arm="
_PEER_ARMS = "presentation:peer_arms="


def original_peer_arms(group: Alert) -> dict[str, int]:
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


_JOINED = re.compile(r"member joined (\S+) arm=(\d+) at=(\S+)")


def _joined(ticker: str, arm: int, at: datetime, *, plain: bool = False) -> str:
    """Trace line of a market-wide alert: ``ticker``'s first step fired with it, on
    ``arm`` at ``at``. Read back by ``_joins`` when the gates are rebuilt. ``plain``: a
    join in the poll that made the row, written as main writes it (see ``_joins``)."""
    if plain:
        return f"member joined {ticker.upper()}"
    return f"member joined {ticker.upper()} arm={arm} at={at.isoformat()}"


def _joins(alert: Alert) -> dict[str, tuple[int, datetime]]:
    """Each member's step in a market-wide row: ``ticker -> (arm, fired at)``. A member
    that joined in the poll that made the row has a plain ``member joined X`` line (as
    main writes it): in a row this version made, it fired with the row, on the arm its
    ``group:join_arm`` tag names (0 without one). In a row of an earlier version a plain
    line says nothing about arm or time."""
    out: dict[str, tuple[int, datetime]] = {}
    plain: list[str] = []
    for line in alert.gate_trace:
        m = _JOINED.fullmatch(line)
        if m is None:
            if line.startswith("member joined ") and len(line.split()) == 3:
                plain.append(line.split()[2].upper())
            continue
        try:
            out[m[1]] = (int(m[2]), datetime.fromisoformat(m[3]))
        except ValueError:
            continue
    if plain and _dated_from_the_start(alert, out):
        arms: dict[str, int] = {}
        for tag in alert.gate_trace:
            if tag.startswith(_JOIN_ARM):
                try:
                    ticker, arm = json.loads(tag.removeprefix(_JOIN_ARM))
                    arms[str(ticker).upper()] = int(arm)
                except (ValueError, TypeError):
                    continue
        for tk in plain:
            out.setdefault(tk, (arms.get(tk, 0), alert.created_at))
    return out


def _dated_from_the_start(alert: Alert, joins: dict[str, tuple[int, datetime]]) -> bool:
    """True when a market-wide row has its maker's own join in it (dated at creation, to
    Mongo's millisecond): this version made it, so every member that fired has a line."""
    return any(
        timedelta(0) <= at - alert.created_at < timedelta(milliseconds=1)
        for _, at in joins.values()
    )


def _unused_floor(lad: _Ladder) -> bool:
    """A raised arm on which no alert was made (steps carried onto it do not count)."""
    return lad.arm >= UNRECONCILED_ARM_BASE and not any(
        f[2] >= UNRECONCILED_ARM_BASE for f in lad.fired - lad.carried
    )


@dataclass
class _Ladder:
    arm: int = 0
    fired: set[tuple[int, str, int]] = field(default_factory=set)  # (level, direction, arm)
    digest_dirs: set[str] = field(default_factory=set)  # 2.5% row fired today, per direction
    ladder_dirs: set[str] = field(default_factory=set)  # any ladder step fired today
    alert_ids: dict[tuple[int, str, int], str] = field(default_factory=dict)
    # Steps of an earlier arm that no reset has ended, kept in force on the current arm
    # (a subset of ``fired``): the arm went up without a reset, or a stored row could
    # not say which arm a group member was on.
    carried: set[tuple[int, str, int]] = field(default_factory=set)
    ref_type: str | None = None  # reference the fired steps were measured against [O-76]


@dataclass
class _Held:
    level: int
    direction: str
    observed_at: datetime | None
    polls: int = 0


@dataclass
class _StoryState:
    rank: int = -1
    alert_id: str | None = None
    max_ladder: int = 0
    upgraded: bool = False
    digested_at: datetime | None = None
    digested_level: int | None = None
    baseline: int | None = None
    deferred_id: str | None = None  # the DIGEST_PRIORITY row waiting for the next digest
    deferred_until: datetime | None = None  # next work-window start
    # news conditions (early_move, critical_news) already proposed as an interrupt for this
    # story: after a digest only a condition that is new may push, once [O-66]
    conds: set[str] = field(default_factory=set)


@dataclass
class _Group:
    direction: str
    window_start: datetime
    alert_id: str
    members: list[str]


def _seen_move(x: Alert | AlertCandidate) -> float | None:
    """The move Danny was shown. None while the price is dead: the stored number is the last
    known one, so it is no ladder step he has seen and no new move either [O-84]."""
    if x.price_stale:
        return None
    return x.move_pct if isinstance(x, Alert) else x.move_day


def _floor_minute(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0)


def _dt(v: str | None) -> datetime | None:
    return None if v is None else datetime.fromisoformat(v)


class AlertGates:
    def __init__(
        self,
        cfg: Settings,
        quiet: QuietHours,
        calendar: MarketCalendar,
        clock: Clock,
        peers: PeersFn | None = None,
        *,
        split_guard: SplitGuard | None = None,
    ) -> None:
        self.cfg = cfg
        self.quiet = quiet
        self.calendar = calendar
        self.clock = clock
        self.peers: PeersFn = peers or dict
        self.split = split_guard or SplitGuard(cfg)
        self.ladder = effective_ladder(cfg)
        self.rungs: tuple[int, ...] = tuple(level_int(x) for x in self.ladder)
        self.first_rung = self.rungs[0]
        self.rearm = rearm_below(cfg)
        self.trigger = cfg.price.trigger_pct
        self.digest_pct = min(cfg.price.digest_pct, self.trigger)
        self.peer_pct = cfg.price.market_wide_peer_frac * self.trigger
        self.mw_min = max(2, cfg.price.market_wide_min_tickers)
        self.mw_window = timedelta(minutes=cfg.price.market_wide_window_min)
        self.hold_polls = max(0, cfg.price.price_only_hold_polls)
        a = cfg.alerts
        self.cooldown = timedelta(minutes=a.ticker_cooldown_min)
        self.max_hour = a.max_interrupts_per_hour
        self.max_day = a.max_interrupts_per_day
        self.exempt_pct = a.hourly_cap_exempt_ladder_pct
        self.breakthrough = {x.strip().lower() for x in a.quiet_hours_breakthrough}
        self.breakthrough_pct = a.quiet_breakthrough_pct
        self._reset_day(None)
        # Moves held because they may already have alerted: ticker -> direction ->
        # (ladder level, date of the quote that showed it), and the last live reset seen.
        self.history_day: date | None = None
        self.standing: dict[str, dict[str, tuple[int, datetime]]] = {}
        self.resets: dict[str, datetime] = {}
        self.stories: dict[str, _StoryState] = {}
        self.story_alerts: dict[str, Alert] = {}  # story alerts survive the day reset
        # what a digest showed: ticker -> direction -> (step, reference close, when)
        self.told: dict[str, dict[str, tuple[int, float, datetime]]] = {}

    # ------------------------------------------------------------ day state
    def _reset_day(self, day: date | None) -> None:
        self.day = day
        self.ladders: dict[str, _Ladder] = {}
        self.holds: dict[str, _Held] = {}
        self.split_holds: set[str] = set()
        self.interrupts: list[datetime] = []
        self.last_interrupt: dict[str, tuple[datetime, int]] = {}
        self.groups: dict[str, _Group] = {}
        self.peer_cross: dict[str, tuple[int, datetime, ReferenceType]] = {}
        self.keys: set[str] = set()
        self.alerts: dict[str, Alert] = {}
        self._group_rows: list[tuple[Alert, str, int]] = []  # undated group members of a rebuild

    def _roll(self, now: datetime) -> None:
        day = self.calendar.session_day(now)
        if self.history_day != day:  # a new session day starts afresh
            self.history_day, self.standing, self.resets = day, {}, {}
        if self.day != day:
            self._reset_day(day)
            # story alerts stay known (O-52: one story = one alert across days)
            for a in self.story_alerts.values():
                self.alerts[a.id] = a
                self.keys.add(a.dedupe_key)

    def _lad(self, ticker: str) -> _Ladder:
        return self.ladders.setdefault(ticker.upper(), _Ladder())

    def _adjusted_move(self, ticker: str, st: PriceState) -> float | None:
        if st.price is None or st.ref_price is None:
            return st.move_day
        if st.reference_type is ReferenceType.SESSION_CLOSE:  # already post-action [O-76]
            return st.move_day
        ref = self.split.adjusted_ref(ticker, st.session_day, st.ref_price)
        return (st.price - ref) / ref * 100.0

    def rung_of(self, move: float | None) -> int:
        """Highest ladder level (whole %) that abs(move) has reached, 0 below the first."""
        if move is None:
            return 0
        hit = [r for lvl, r in zip(self.ladder, self.rungs, strict=True) if abs(move) >= lvl]
        return max(hit) if hit else 0

    # ------------------------------------------------------------ per-poll observation
    def _set_reference(self, ticker: str, lad: _Ladder, reference: ReferenceType) -> bool:
        """A session-close move starts its own ladder, including during group replay."""
        previous = lad.ref_type
        lad.ref_type = reference.value
        # Losing the bell print on restart falls back to the previous
        # close. That is not a second bell: retain the recovered ladder.
        if (
            previous is None
            or previous == lad.ref_type
            or reference is not ReferenceType.SESSION_CLOSE
        ):
            return False
        rearm = bool(lad.digest_dirs or lad.ladder_dirs or any(f[2] == lad.arm for f in lad.fired))
        if rearm:
            lad.arm += 1
            log.info("gates.rearm_reference", ticker=ticker, arm=lad.arm, reference=lad.ref_type)
        lad.digest_dirs.clear()
        lad.ladder_dirs.clear()
        self.holds.pop(ticker, None)
        self.split_holds.discard(ticker)
        return rearm

    def observe(self, ticker: str, state: PriceState, now: datetime) -> bool:
        """Call on every price poll for every watched ticker: re-arms ladders [O-51], drops
        stale holds and tracks when each ticker crossed the market-wide peer level.

        Returns True when the ticker re-armed: the caller should then persist
        :meth:`arm_record` (``observe_persist`` does it), so a re-arm is not lost if the
        process restarts before its next alert [review #18 item 3]."""
        self._roll(now)
        ticker = ticker.upper()
        rearmed = False
        move = self._adjusted_move(ticker, state)
        self._track_peer(ticker, move, state.observed_at or now, state.reference_type)
        if move is None:
            return False
        lad = self._lad(ticker)
        if state.ref_price is not None:
            rearmed = self._set_reference(ticker, lad, state.reference_type)
        if abs(move) < self.rearm:
            rearmed = self.apply_reset(ticker, state.observed_at)
            if rearmed:
                log.info("gates.rearm", ticker=ticker, arm=lad.arm, move=round(move, 3))
        held = self.holds.get(ticker)
        if held is not None and (
            abs(move) < self.trigger or direction_of(move) != Direction(held.direction)
        ):
            del self.holds[ticker]
        if ticker in self.split_holds and not self.split.suspicious(
            move, state.price, state.ref_price
        ):
            self.split_holds.discard(ticker)
        return rearmed

    # ------------------------------------------------------------ history across sources
    def apply_reset(self, ticker: str, at: datetime | None) -> bool:
        """The one place where a fired step or a standing hold ends [O-51, O-77].

        ``at`` is the date of a live quote under the re-arm level. It ends only what is
        dated strictly before it (a quote dated exactly at an alert is the one that made it,
        or an older one): a step whose alert was made earlier, a hold made earlier. A price
        left over from before (a stale snapshot, a quote that stopped updating) is
        therefore not a reset, and neither is a change of sign without such a quote.
        Returns True when the ladder re-armed (the caller persists the arm record)."""
        if at is None:
            return False
        ticker = ticker.upper()
        if self.resets.get(ticker, at) <= at:
            self.resets[ticker] = at
        dirs = self.standing.get(ticker, {})
        for d in [d for d, (_, since) in dirs.items() if since < at]:
            del dirs[d]
        if not dirs:
            self.standing.pop(ticker, None)
        lad = self._lad(ticker)
        current = [f for f in lad.fired if f[2] == lad.arm and f[0] >= self.first_rung]
        if not current or any(not self._ended(ticker, f, at) for f in current):
            return False
        lad.arm += 1
        return True

    def merge_history(
        self,
        day: date,
        holds: Iterable[tuple[str, str, int, datetime]] = (),
        resets: Iterable[tuple[str, datetime]] = (),
    ) -> None:
        """Join what one more source knows of ``day``: a hold is only ever raised (the
        highest level and the latest date any source has), and the latest reset wins.
        Fired steps are joined by :meth:`rebuild` from the union of all stored alerts."""
        if self.history_day != day:
            self.history_day, self.standing, self.resets = day, {}, {}
        for ticker, at in resets:
            if self.resets.get(ticker, at) <= at:
                self.resets[ticker] = at
        for ticker, direction, level, since in holds:
            if since < self.resets.get(ticker, since):
                continue  # a reset seen after it has already ended this hold
            dirs = self.standing.setdefault(ticker, {})
            old = dirs.get(direction, (0, since))
            dirs[direction] = (max(old[0], level), max(old[1], since))

    def settle_history(self) -> bool:
        """Every source is joined: apply the resets to what they brought, then let a
        fired step on the current arm stand in for the hold it answers. True when a
        ladder re-armed."""
        rearmed = [tk for tk, at in list(self.resets.items()) if self.apply_reset(tk, at)]
        for tk in rearmed:
            log.info("gates.rearm", ticker=tk, arm=self._lad(tk).arm, observed=self.resets[tk])
        self.release_answered_holds()
        return bool(rearmed)

    def release_answered_holds(self) -> bool:
        """With known history, a step delivered on the current arm at or above a hold, on
        the same side, stands in for it: the hold ends. True when one did. The engine
        calls this at every join of the sources and after every poll, so the hold ends at
        the same point whether Mongo came back before or after that step [O-77]."""
        released = False
        for tk, dirs in list(self.standing.items()):
            for d in [d for d, (level, _) in dirs.items() if self.step_fired(tk, level, d)]:
                del dirs[d]
                released = True
            if not dirs:
                del self.standing[tk]
        return released

    def standing_level(self, ticker: str, direction: str) -> int:
        """The ladder level held for a move that may already have alerted, 0 for none."""
        return self.standing.get(ticker.upper(), {}).get(direction, (0, None))[0]

    def step_fired(self, ticker: str, level: int, direction: str) -> bool:
        """True when known history has this ladder step fired and not reset since. A step
        fired before a reset says nothing about a move standing after it."""
        lad = self._lad(ticker)
        return any(f[0] >= level and f[1] == direction and f[2] == lad.arm for f in lad.fired)

    def below_rearm(self, ticker: str, state: PriceState) -> bool:
        """True when this observation is a reset: the move is under the re-arm level."""
        move = self._adjusted_move(ticker.upper(), state)
        return move is not None and abs(move) < self.rearm

    def _arm_so_far(self, ticker: str, direction: str) -> int:
        """During a rebuild, in order of creation: the arm the rows read so far put
        ``ticker`` on. A step of ``direction`` already on that arm had to be ended by a
        reset before the ticker could cross again, so the next crossing is one arm on."""
        lad = self._lad(ticker)
        taken = [f[2] for f in lad.fired if f[1] == direction and f[0] >= self.first_rung]
        return max(lad.arm, max(taken, default=-1) + 1)

    def _fired_at(self, ticker: str, alert: Alert) -> datetime:
        """When ``ticker``'s step fired in ``alert``: when the alert was made, or for a
        market-wide alert when that member joined it. A row from before joins were
        dated gets the latest time it can have been: its last change within the window."""
        if alert.kind is not AlertKind.MARKET_WIDE or alert.window_start is None:
            return alert.created_at
        joined = _joins(alert).get(ticker.upper())
        if joined is not None:
            return joined[1]
        return max(alert.created_at, min(alert.updated_at, alert.window_start + self.mw_window))

    def _ended(self, ticker: str, step: tuple[int, str, int], at: datetime | None) -> bool:
        """True when a live quote under the re-arm level dated ``at`` ends ``step``: only
        when it is dated strictly after the step fired [O-51]."""
        alert = self.alerts.get(self._lad(ticker).alert_ids.get(step, ""))
        return at is not None and (alert is None or self._fired_at(ticker, alert) < at)

    def carry_live_steps(self, ticker: str) -> None:
        """Keep in force, on the current arm, every step of another arm that no known
        reset has ended [O-41, O-51].

        Liveness is a matter of dates, not of arm numbers: a step is delivered and
        standing until a live quote under the re-arm level dated after it. The arm only
        makes alert ids distinct. It goes up without a reset when a ticker starts with
        unknown history, so the steps are carried then. Between two ordinary arms nothing
        is carried: only a reset moves from one to the next."""
        lad = self._lad(ticker)
        for f in lad.carried:
            lad.fired.discard(f)
            lad.alert_ids.pop(f, None)
        lad.carried = set()
        reset = self.resets.get(ticker.upper())
        for step in sorted(lad.fired):
            level, d, arm = step
            alert = self.alerts.get(lad.alert_ids.get(step, ""))
            here = (level, d, lad.arm)
            if arm == lad.arm or alert is None or here in lad.fired:
                continue
            if lad.arm < UNRECONCILED_ARM_BASE or self._ended(ticker, step, reset):
                continue
            lad.fired.add(here)
            lad.carried.add(here)
            lad.alert_ids[here] = alert.id

    def raise_arm(self, ticker: str, floor: int, now: datetime, *, renew: bool = False) -> None:
        """Start a ticker with unknown stored history on an arm no stored alert can hold,
        so whatever it alerts next has its own id.

        Steps that local evidence proves fired stay in force on the raised arm until a
        real reset (``carry_live_steps``). ``renew`` replaces an arm raised earlier: the
        record of what fired on it is lost [O-41, O-51]."""
        self._roll(now)
        lad = self._lad(ticker)
        if lad.arm >= UNRECONCILED_ARM_BASE and not renew:
            return  # an arm raised earlier in this outage stays
        lad.arm = max(lad.arm, floor)
        self.carry_live_steps(ticker)

    def drop_unused_floors(self, keep: Collection[str] = ()) -> None:
        """Stored history is known again: a raised arm that never fired goes back, so the
        stored alerts and arm record decide (and still block their own ladder steps)."""
        for tk, lad in self.ladders.items():
            if tk in keep:
                continue
            if _unused_floor(lad):
                lad.arm = max((f[2] for f in lad.fired - lad.carried), default=0)
                self.carry_live_steps(tk)

    async def observe_persist(
        self, ticker: str, state: PriceState, now: datetime, store: Store
    ) -> bool:
        """Persist price resets. A bell switch is reconstructed from the
        alert reference or snapshot, so needs no extra arm write."""
        switching = (
            state.reference_type is ReferenceType.SESSION_CLOSE
            and self._lad(ticker).ref_type != ReferenceType.SESSION_CLOSE.value
        )
        rearmed = self.observe(ticker, state, now)
        if rearmed and not switching:
            await store.set_ingest_state(self.arm_record(now))
        return rearmed

    def arm_record(self, now: datetime) -> IngestState:
        """Today's arm counters as a small key-value record (``gates:arms``)."""
        arms = {
            tk: lad.arm for tk, lad in self.ladders.items() if lad.arm and not _unused_floor(lad)
        }
        day = None if self.day is None else self.day.isoformat()
        # The date of each ticker's last reset goes with its counter: a reader that lost
        # its local files can then tell a counter that a reset moved from one that was
        # raised for unknown history, and does not carry the ended step onto it [O-51].
        resets = (
            {tk: at.isoformat() for tk, at in sorted(self.resets.items())}
            if self.history_day == self.day
            else {}
        )
        return IngestState(
            key=ARMS_KEY,
            last_success=now,
            cursor=json.dumps({"day": day, "arms": arms, "resets": resets}),
        )

    @staticmethod
    def resets_from_record(rec: IngestState | None, session_day: date) -> dict[str, datetime]:
        """The reset dates of ``arm_record``; none from a record made before they were kept."""
        if rec is None or not rec.cursor:
            return {}
        try:
            data = json.loads(rec.cursor)
            if data.get("day") != session_day.isoformat():
                return {}
            return {
                str(k): datetime.fromisoformat(v) for k, v in (data.get("resets") or {}).items()
            }
        except (ValueError, TypeError, AttributeError):
            return {}

    @staticmethod
    def counted_resets_from_record(rec: IngestState | None, session_day: date) -> dict[str, int]:
        """The counters of a record made before reset dates were kept (by ``main``). That
        code raised a counter only when a live reset ended a delivered step, so each
        counter is a count of recorded resets, not a floor for unknown history [O-51]."""
        if rec is None or not rec.cursor:
            return {}
        try:
            data = json.loads(rec.cursor)
            if data.get("day") != session_day.isoformat() or "resets" in data:
                return {}
            arms = {str(k).upper(): int(v) for k, v in (data.get("arms") or {}).items()}
        except (ValueError, TypeError, AttributeError):
            return {}
        return {tk: arm for tk, arm in arms.items() if 0 < arm < UNRECONCILED_ARM_BASE}

    @staticmethod
    def arms_from_record(rec: IngestState | None, session_day: date) -> dict[str, int]:
        if rec is None or not rec.cursor:
            return {}
        try:
            data = json.loads(rec.cursor)
        except ValueError:
            return {}
        if data.get("day") != session_day.isoformat():
            return {}
        return {str(k): int(v) for k, v in (data.get("arms") or {}).items()}

    def _track_peer(
        self, ticker: str, move: float | None, at: datetime, reference: ReferenceType
    ) -> None:
        if move is None or abs(move) < self.peer_pct:
            self.peer_cross.pop(ticker, None)
            return
        sign = 1 if move > 0 else -1
        prev = self.peer_cross.get(ticker)
        if prev is None or prev[0] != sign or prev[2] is not reference:
            # A crossing this engine did not see (it restarted without its snapshot) is
            # no later than the alert already delivered for it: a standing move is not a
            # new member of a later group.
            lad = self._lad(ticker)
            step = (self.first_rung, "up" if sign > 0 else "down", lad.arm)
            sent = self.alerts.get(lad.alert_ids.get(step, "")) if step in lad.fired else None
            if sent is not None and sent.reference_type is not reference:
                sent = None  # measured from another reference: a new crossing [O-76]
            when = at if sent is None else min(at, self._fired_at(ticker, sent))
            self.peer_cross[ticker] = (sign, when, reference)

    def _same_reference(self, group: _Group, c: AlertCandidate) -> bool:
        """A market-wide group is one move against one reference. A group formed before the
        bell (previous close) never takes in an after-hours move measured from today's
        close, and the other way round [O-76]."""
        alert = self.alerts.get(group.alert_id)
        if alert is None or alert.reference_type is c.reference_type:
            return True
        # On restart the stored group can outlive the closing print.
        # Allow the usual previous-close join if its leader also fell back.
        if alert.reference_type is ReferenceType.SESSION_CLOSE:
            leader = self.peers().get(alert.tickers[0])
            return leader is not None and leader.reference_type is c.reference_type
        return False

    def _peers_with(
        self,
        ticker: str,
        direction: Direction,
        now: datetime,
        reference: ReferenceType | None = None,
    ) -> list[str]:
        """Other watched tickers past ``0.75 x trigger`` in ``direction`` that crossed that
        level within the market-wide window [O-50]. With ``reference``, only peers whose
        move is measured from the same kind of reference count [O-76]."""
        sign = 1 if direction is Direction.UP else -1
        states = {tk.upper(): st for tk, st in self.peers().items()}
        for tk, st in states.items():
            self._track_peer(
                tk, self._adjusted_move(tk, st), st.observed_at or now, st.reference_type
            )
        out = []
        for tk, (s, at, crossed_from) in self.peer_cross.items():
            if tk == ticker or s != sign:
                continue
            if reference is not None and crossed_from is not reference:
                continue
            if now - at <= self.mw_window:
                out.append(tk)
        return sorted(out)

    # ------------------------------------------------------------ digest carry-over
    def mark_digested(self, story_id: str, ladder_level: int, at: datetime) -> None:
        """The digest delivered ``story_id`` at ``at`` while its move stood at
        ``ladder_level``: it may interrupt later only one ladder step higher [O-41]."""
        st = self.stories.setdefault(story_id, _StoryState())
        st.digested_at = at
        st.digested_level = ladder_level
        st.baseline = None

    def mark_told(self, row: Alert, at: datetime) -> None:
        """The digest showed ``row``'s move: the same move, measured from the same close, is no
        news after the 04:00 ET reset either, whatever story comes along [O-41]."""
        move = _seen_move(row)
        if row.direction is None or move is None or abs(move) < self.digest_pct:
            return
        group = row.kind is AlertKind.MARKET_WIDE
        for ticker in row.members or row.tickers:
            level = self.first_rung if group else self.rung_of(move)
            way = direction_of(move) or row.direction
            self.told.setdefault(ticker.upper(), {})[way.value] = max(
                (level, row.ref_price, at),
                self.told.get(ticker.upper(), {}).get(way.value, (-1, row.ref_price, at)),
                key=lambda t: (t[1] == row.ref_price, t[0], t[2]),
            )

    def _told(self, c: AlertCandidate, direction: Direction) -> int:
        """The step of this move that a digest already showed, -1 for none. A reset (under the
        re-arm level) since then makes it a new move [O-51]."""
        found = self.told.get(c.ticker.upper(), {}).get(direction.value)
        if found is None:
            return -1
        level, ref, at = found
        reset = self.resets.get(c.ticker.upper())
        if abs(ref - c.ref_price) > SAME_CLOSE * ref or (reset is not None and reset > at):
            return -1
        return level

    def note_delivered(self, alert_id: str, key: str, at: datetime) -> None:
        """Stamp the gates' own copy of an alert (``delivered[key]``, first time wins), so a
        later update written back from that copy carries the stamp too."""
        for a in (self.alerts.get(alert_id), self.story_alerts.get(alert_id)):
            if a is not None and key not in a.delivered:
                a.delivered = {**a.delivered, key: at}

    # ------------------------------------------------------------ the gates
    def apply(self, candidate: AlertCandidate, now: datetime) -> GateResult:
        return self._commit(candidate, self._apply(candidate, now))

    def _commit(self, c: AlertCandidate, res: GateResult) -> GateResult:
        if res.action == "new" and res.alert is not None:
            self._record(res.alert, c)
        elif res.group_join and res.alert is not None:
            staged = res.alert
            assert staged.direction is not None
            direction = staged.direction.value
            self.groups[direction].members = list(staged.members)
            row = self.alerts[staged.id]
            row.members, row.tickers = staged.members, staged.tickers
            row.updated_at, row.gate_trace = staged.updated_at, staged.gate_trace
            self._fire_ladder(self._lad(c.ticker), self.first_rung, direction, row.id)
            res.alert = row
        elif res.story_attachment and res.alert is not None:
            self.alerts[res.alert.id] = res.alert
            self._record_rest_story(res.alert)
        elif res.deferred_update and res.alert is not None:
            # Keep the ladder and deferred observation together.
            row = res.alert
            self.keys.discard(self.story_alerts[row.id].dedupe_key)
            self.alerts[row.id] = self.story_alerts[row.id] = row
            self.keys.add(row.dedupe_key)
            if c.origin == "ladder" and c.ladder_level is not None and c.direction is not None:
                self._fire_ladder(self._lad(c.ticker), c.ladder_level, c.direction.value, row.id)
        if c.story_id is not None and c.tier is Tier.INTERRUPT and c.kind in NEWS_CONDITIONS:
            # remembered whatever the outcome, so a condition true before the digest is never
            # treated as new information after it [O-66]
            self.stories.setdefault(c.story_id, _StoryState()).conds.add(c.kind.value)
        return res

    def _apply(self, candidate: AlertCandidate, now: datetime) -> GateResult:
        self._roll(now)
        c = candidate
        trace = list(c.trace)
        ticker = c.ticker.upper()
        direction = c.direction or direction_of(c.move_day)
        lad = self._lad(ticker)
        if c.origin == "ladder":
            c = c.with_(arm=lad.arm, direction=direction)

        # ---- ladder state [O-13, O-51]
        if c.origin == "ladder" and c.ladder_level is not None and direction is not None:
            d = direction.value
            if c.ladder_level == DIGEST_ROW_LEVEL:
                if d in lad.digest_dirs or d in lad.ladder_dirs:
                    return GateResult("drop", None, [*trace, "ladder:digest row already done"])
            elif (c.ladder_level, d, lad.arm) in lad.fired:
                existing_id = lad.alert_ids.get((c.ladder_level, d, lad.arm))
                existing = self.alerts.get(existing_id) if existing_id else None
                if c.story_id and existing is not None and existing.story_id is None:
                    existing = existing.model_copy(deep=True)
                    existing.story_id = c.story_id
                    existing.updated_at = now
                    existing.gate_trace.append(f"story attached {c.story_id}")
                    # the story now owns this alert: its news rows update it, no second push
                    # for the same move [O-15, P6b]
                    return GateResult(
                        "update",
                        existing,
                        [*trace, "ladder:level fired, story attached"],
                        story_attachment=True,
                    )
                if existing is not None and self._better_cause(existing, c, now):
                    return self._replace_cause(existing, c, now, trace)
                return GateResult(
                    "drop", None, [*trace, f"ladder:{c.ladder_level} arm {lad.arm} fired"]
                )

            if self._told(c, direction) >= c.ladder_level:
                return GateResult("drop", None, [*trace, "ladder:move already in the digest"])

        # ---- split guard [O-32]
        released = False
        if c.price is not None and c.origin != "market_wide":
            # Right at a split ratio a story does not vouch for a price step: on a split day
            # there is always one, about the split. News rows still pass [O-32, council A12].
            split_like = c.origin == "ladder" and near_split_ratio(c.price, c.ref_price)
            verdict = self.split.check(
                ticker,
                c,
                has_story=c.story_id is not None and not split_like,
                second_source_confirms=c.second_source_confirms,
            )
            if verdict == "hold":
                self.split_holds.add(ticker)
                log.warning("gates.split_hold", ticker=ticker, move=c.move_day)
                return GateResult("hold", None, [*trace, "split_guard:hold"])
            if verdict == "release":
                released = True
                self.split_holds.discard(ticker)
                trace.append("split_guard:release")

        is_price_interrupt = c.kind is AlertKind.PRICE_ONLY and c.tier is Tier.INTERRUPT

        # ---- provisional reference [O-50]. A story does not make an undated close right, so
        # every price step waits; news rows do not [O-84]
        if c.origin == "ladder" and c.ref_provisional:
            return GateResult("hold", None, [*trace, "ref:provisional, price step held"])

        # ---- price-only hold + peer check [O-24, O-40, O-50]
        if is_price_interrupt and direction is not None:
            # backfilled moves go to the digest anyway: no confirm-poll hold (P8a backfill)
            if not released and self.hold_polls > 0 and not c.is_backfill:
                res = self._hold(ticker, c, direction, trace)
                if res is not None:
                    return res
                trace.append("hold:released")
            # only the first step can be grouped: 7% and 10% steps always push on their own
            # (O-24 escalation, O-49 never silenced) [review #18 item 1]
            if c.ladder_level is not None and c.ladder_level > self.first_rung:
                trace.append("peers:skipped, step above the first")
            else:
                group = self.groups.get(direction.value)
                if (
                    group is not None
                    and now - group.window_start <= self.mw_window
                    and self._same_reference(group, c)
                ):
                    return self._join_group(group, c, now, trace)
                peers = self._peers_with(ticker, direction, now, c.reference_type)
                if len(peers) + 1 >= self.mw_min:
                    c = self._market_wide(c, direction, peers, now)
                    trace.append(f"market_wide:{'+'.join(c.members)}")
                else:
                    trace.append("peers:calm")

        # ---- one alert per story [O-41]
        beside = self._news_beside_group(c)
        if beside is not None:
            trace.append(f"story:held by a market-wide alert, {beside.value} of its own")
        elif c.story_id is not None:
            res = self._story_gate(c, now, trace)
            if res is not None:
                return res

        tier = c.tier
        deferred = False
        exempt_used = False

        # ---- interrupt window [D-17, O-01, O-47]
        if tier is Tier.INTERRUPT:
            if c.is_backfill:
                tier, deferred = Tier.DIGEST_PRIORITY, True
                trace.append("window:backfill goes to the digest")
            elif self.quiet.is_quiet(now) and not self._breaks_through(c):
                tier, deferred = Tier.DIGEST_PRIORITY, True
                trace.append("window:outside work hours, deferred")

        if deferred and c.story_id is not None:
            res = self._deferred_story_update(c, now, trace)
            if res is not None:
                return res

        if tier is Tier.INTERRUPT and beside is Tier.DIGEST_PRIORITY:
            tier = Tier.DIGEST_PRIORITY  # one selloff is not several pushes [O-85]

        # a DIGEST row made outside the work window (or from backfill) waits for the next
        # digest like a deferred interrupt, so it counts as pending [O-16, O-47]
        if tier is Tier.DIGEST and (c.is_backfill or self.quiet.is_quiet(now)):
            deferred = True
            trace.append("window:digest row outside work hours, deferred")

        # ---- per-ticker cooldown [O-13, O-24]
        if tier is Tier.INTERRUPT and c.kind is not AlertKind.MARKET_WIDE:
            last = self.last_interrupt.get(ticker)
            escalation = (
                c.origin == "ladder"
                and c.ladder_level is not None
                and c.ladder_level > self.first_rung
            )
            if last is not None and now - last[0] < self.cooldown and c.priority >= last[1]:
                if escalation:
                    trace.append("cooldown:bypassed by ladder escalation")
                elif c.is_critical_confirmed:
                    # P6b choice (P6a review note 5): a second confirmed critical event on
                    # the same ticker is a different story and must reach Danny, like a
                    # ladder escalation; it is also cap-exempt [O-14, O-49]
                    trace.append("cooldown:bypassed by confirmed critical news")
                else:
                    tier = Tier.DIGEST_PRIORITY
                    trace.append("cooldown:60 min per ticker")

        # ---- global budget [O-13, O-40, O-49]
        if tier is Tier.INTERRUPT:
            hour = sum(1 for t in self.interrupts if now - t < timedelta(hours=1))
            spent = hour >= self.max_hour or len(self.interrupts) >= self.max_day
            if spent:
                exempt = c.is_critical_confirmed or self._top_step(c) >= self.exempt_pct
                if exempt:
                    exempt_used = True
                    trace.append("budget:exempt (>=7% step or confirmed critical)")
                else:
                    tier = Tier.DIGEST_PRIORITY
                    trace.append(f"budget:spent ({hour}/h, {len(self.interrupts)}/day)")

        alert = self._build(c, tier, deferred, exempt_used, now, trace)

        # ---- dedupe [O-38]
        if alert.dedupe_key in self.keys:
            return GateResult("drop", None, [*trace, "dedupe:key exists"])

        return GateResult("new", alert, alert.gate_trace)

    @staticmethod
    def _better_cause(row: Alert, c: AlertCandidate, now: datetime) -> bool:
        """A price step that named a weak cause, and now has a better one [O-81]: another
        story, once per alert, never on a market-wide row. The same story getting confirmed is
        no replacement but a new label (``Engine._confirm_causes``)."""
        if (
            row.kind is AlertKind.MARKET_WIDE
            or row.ladder_level is None
            or c.story_id in (None, row.story_id)
            or now - row.created_at > CAUSE_WINDOW
            or not better(c.cause, row.cause)
        ):
            return False
        return not any(x.startswith(_CAUSE_REPLACED) for x in row.gate_trace)

    @staticmethod
    def _replace_cause(
        row: Alert, c: AlertCandidate, now: datetime, trace: list[str]
    ) -> GateResult:
        """The same alert with another story: an update, never a push. Nothing in the dedupe
        key of a price step changes."""
        old = row.story_id
        # one copy: the model refuses the two news references changing one at a time
        row = row.model_copy(
            update={
                "story_id": c.story_id,
                "corroboration": c.corroboration,
                "score": c.score,
                "updated_at": now,
                # measured from the news that was replaced
                "move_since_news_pct": None,
                "news_ref_price": None,
                "news_ref_time": None,
            },
            deep=True,
        )
        row.gate_trace.append(f"{_CAUSE_REPLACED}{old} by {c.story_id}")
        return GateResult(
            "update",
            row,
            [*trace, "ladder:level fired, better cause"],
            story_attachment=True,
            cause_changed=True,
        )

    def _hold(
        self, ticker: str, c: AlertCandidate, direction: Direction, trace: list[str]
    ) -> GateResult | None:
        """Hold a confirmed price-only candidate for ``price_only_hold_polls`` newer polls
        [O-40]. None means the hold is over."""
        d = direction.value
        held = self.holds.get(ticker)
        hold = GateResult("hold", None, [*trace, "hold:price_only, confirm poll"])
        if held is None or held.direction != d:
            self.holds[ticker] = _Held(c.ladder_level or 0, d, c.observed_at, 0)
            return hold
        obs, prev = c.observed_at, held.observed_at
        if obs is not None and (prev is None or obs > prev):
            if prev is not None and obs - prev > HOLD_MAX_GAP:  # not the next poll: restart
                held.polls = 0
            else:
                held.polls += 1
            held.observed_at = obs
        if held.polls < self.hold_polls:
            return hold
        del self.holds[ticker]
        return None

    def _deferred_story_update(
        self, c: AlertCandidate, now: datetime, trace: list[str]
    ) -> GateResult | None:
        """Outside the interrupt window a story keeps ONE DIGEST_PRIORITY row until the next
        digest (work start): a later step, or the same story after the 04:00 ET reset, updates
        that row with the highest move instead of adding rows [O-41, review #18 item 4]."""
        assert c.story_id is not None
        st = self.stories.get(c.story_id)
        if st is None or st.deferred_id is None or st.deferred_until is None:
            return None
        if now >= st.deferred_until:
            return None
        row = self.alerts.get(st.deferred_id) or self.story_alerts.get(st.deferred_id)
        if row is None:
            return None
        row = row.model_copy(deep=True)
        # Compare observations on the same basis. Once the bell print
        # is unavailable a larger move against that print cannot win.
        fallback = (
            row.reference_type is ReferenceType.SESSION_CLOSE
            and c.reference_type is ReferenceType.PREV_REGULAR_CLOSE
            and row.session_day == c.session_day
            and row.ref_price != c.ref_price
        )
        # a dead price never replaces a number; the first live one replaces a dead one [O-84]
        if (
            c.move_day
            and not c.price_stale
            and (fallback or row.price_stale or abs(c.move_day) > abs(row.move_pct or 0.0))
        ):
            # Capture the observation before commit fires the new rung. A
            # deferred row's original key and timestamp can predate a re-arm.
            ladder = self._lad(c.ticker)
            direction = direction_of(c.move_day)
            assert direction is not None
            prior = (self.first_rung, direction.value, ladder.arm) in ladder.fired
            crossing = json.dumps([ladder.arm, now.isoformat(), prior])
            row.gate_trace.append(OBSERVATION_CROSSING + crossing)
            # The price and its comparisons are one observation. Update the paired news
            # reference together, including when it first becomes available [O-35, O-76].
            new_reference = row.session_day != c.session_day or (
                c.reference_type is ReferenceType.SESSION_CLOSE
                and row.reference_type != c.reference_type
            )
            row = row.model_copy(
                update={
                    "price": c.price,
                    "move_pct": c.move_day,
                    "ref_price": c.ref_price,
                    "ref_time": c.ref_time,
                    "reference_type": c.reference_type,
                    "prev_close_price": c.prev_close_price,
                    "move_prev_close_pct": c.move_prev_close,
                    "move_since_news_pct": c.move_since_news,
                    "news_ref_price": c.news_ref_price,
                    "news_ref_time": c.news_ref_time,
                    "session_day": c.session_day,
                    "session": c.session,
                    "extended": c.extended,
                    "confidence": c.confidence,
                    "price_stale": False,
                    # Within a reference the original crossing remains the
                    # dedupe key and the step recovered by a restart.
                    "direction": direction_of(c.move_day) if new_reference else row.direction,
                    "arm": c.arm if new_reference and c.origin == "ladder" else row.arm,
                }
            )
        if (
            row.ladder_level is not None
            and c.ladder_level is not None
            and c.ladder_level > row.ladder_level
        ):
            row.ladder_level = c.ladder_level
        row.updated_at = now
        row.gate_trace.append(f"deferred update step {c.ladder_level} move {c.move_day}")
        return GateResult(
            "update", row, [*trace, "window:story already has a deferred row"], deferred_update=True
        )

    def _top_step(self, c: AlertCandidate) -> int:
        """Highest ladder step among the alert's moves (all members for market_wide), so a
        >=7% move is cap-exempt whatever its origin [O-49, review #18 item 2]."""
        moves = [m for m in (c.move_day, c.top_move) if m is not None]
        top = max((abs(m) for m in moves), default=0.0)
        return max(c.ladder_level or 0, self.rung_of(top))

    def _breaks_through(self, c: AlertCandidate) -> bool:
        if c.event_type is not None and c.event_type.lower() in self.breakthrough:
            return True
        return (
            self.breakthrough_pct is not None
            and (move := _seen_move(c)) is not None
            and abs(move) >= self.breakthrough_pct
        )

    def _news_beside_group(self, c: AlertCandidate) -> Tier | None:
        """Company news whose story hangs on a pushed market-wide alert that never showed it:
        confirmed critical news interrupts [O-85], all other news gets a digest row [O-98],
        once each. None: the ordinary one-alert-per-story rule decides."""
        if c.story_id is None or c.origin != "news":
            return None
        st = self.stories.get(c.story_id)
        held = self.story_alerts.get(st.alert_id) if st is not None and st.alert_id else None
        if (
            st is None
            or st.digested_at is not None
            or held is None
            or held.kind is not AlertKind.MARKET_WIDE
            or held.tier is not Tier.INTERRUPT
        ):
            return None
        critical = c.corroboration is Corroboration.CONFIRMED and c.event_type in CRITICAL_TYPES
        tier = c.tier
        if tier is Tier.INTERRUPT and not critical:
            tier = Tier.DIGEST_PRIORITY
        shown = any(
            a.story_id == c.story_id
            and a.kind is not AlertKind.MARKET_WIDE
            and TIER_RANK[a.tier] >= TIER_RANK[tier]
            for a in self.story_alerts.values()
        )
        return None if shown else tier

    def _story_gate(self, c: AlertCandidate, now: datetime, trace: list[str]) -> GateResult | None:
        assert c.story_id is not None
        st = self.stories.get(c.story_id)
        if st is None:
            return None
        existing = self.alerts.get(st.alert_id) if st.alert_id else None
        if existing is None and st.alert_id:
            existing = self.story_alerts.get(st.alert_id)
        rank = TIER_RANK[c.tier]
        if st.digested_at is not None and c.tier is Tier.INTERRUPT:
            # carry-over rule [O-41] with O-63: the baseline is the step the digest showed,
            # and at least the first rung (a story digested below 4% does not push for the
            # first step after the 04:00 ET reset, ARCH 10.3 seam). A move that has climbed
            # above it pushes, even at the first poll inside the window (O-63 replaces the
            # O-62 "max(digested, current step)" baseline).
            lvl = self.rung_of(_seen_move(c))
            if st.baseline is None:
                st.baseline = max(st.digested_level or 0, self.first_rung)
            new_condition = (
                c.origin == "news"
                and c.kind in NEWS_CONDITIONS
                and c.kind.value not in st.conds
                and (c.kind is not AlertKind.CRITICAL_NEWS or c.is_critical_confirmed)
            )
            if new_condition:
                # O-66: the condition first became true after the digest: new information
                trace.append(f"story:digested, new {c.kind.value} after the digest")
                return None
            if lvl > st.baseline:
                trace.append(f"story:digested, move grew to {lvl}% step")
                return None
            return GateResult(
                "update", existing, [*trace, "story:digested, needs one more ladder step"]
            )
        if rank > st.rank and c.tier is Tier.INTERRUPT and not st.upgraded:
            trace.append("story:upgrade to interrupt")
            return None
        if (
            c.origin == "ladder"
            and c.tier is Tier.INTERRUPT
            and st.rank == TIER_RANK[Tier.INTERRUPT]
            and c.ladder_level is not None
            and c.ladder_level > st.max_ladder
        ):
            trace.append(f"story:higher ladder step {c.ladder_level}%")
            return None
        if rank > st.rank and c.tier is not Tier.INTERRUPT:
            return None
        return GateResult("update", existing, [*trace, "story:already alerted, update"])

    # ------------------------------------------------------------ market-wide
    def _market_wide(
        self, c: AlertCandidate, direction: Direction, peers: list[str], now: datetime
    ) -> AlertCandidate:
        leader = c.ticker.upper()
        members = (leader, *sorted(p for p in peers if p != leader))  # leader first
        states = self.peers()
        moves = [c.move_day] + [self._adjusted_move(tk, states[tk]) for tk in peers if tk in states]
        top = max((m for m in moves if m is not None), key=abs, default=None)
        return c.with_(
            kind=AlertKind.MARKET_WIDE,
            origin="market_wide",
            priority=PRIORITY_P2,
            tickers=members,
            members=members,
            window_start=_floor_minute(now),
            direction=direction,
            top_move=top,
        )

    def _join_group(
        self,
        group: _Group,
        c: AlertCandidate,
        now: datetime,
        trace: list[str],
    ) -> GateResult:
        # Stage both the membership and the covered steps until the store accepts the row.
        alert = self.alerts[group.alert_id].model_copy(deep=True)
        ticker = c.ticker.upper()
        self._date_earlier_members(alert)
        if ticker not in alert.members:
            alert.members.append(ticker)
        alert.tickers = list(alert.members)
        alert.updated_at = now
        # Late joiners can be on a different cycle from the founding peers.
        if c.arm:
            alert.gate_trace.append(_JOIN_ARM + json.dumps([ticker, c.arm]))
        arm = self._lad(ticker).arm
        # The arm and time the joiner's first step fires on (read on rebuild) [O-51]. A
        # join in the poll that made the row fired with it, on the arm the tag above
        # names, so its plain line says all.
        same_poll = now == alert.created_at and arm == c.arm
        alert.gate_trace.append(_joined(ticker, arm, now, plain=same_poll))
        return GateResult(
            "update", alert, [*trace, f"market_wide:joined by {ticker}"], group_join=True
        )

    def _date_earlier_members(self, alert: Alert) -> None:
        """Before a row from an earlier version changes, write down what is still known
        of its undated members: the arm each one's step is on and the latest time it can
        have fired. The change moves ``updated_at``, the only bound on that time, so a
        reset a member had before it would otherwise look older than the step [O-51]."""
        joins = _joins(alert)
        if _dated_from_the_start(alert, joins):
            return
        for tk in alert.members or alert.tickers:
            if tk.upper() in joins:
                continue
            lad = self._lad(tk)
            arm = next((s[2] for s, i in sorted(lad.alert_ids.items()) if i == alert.id), lad.arm)
            alert.gate_trace.append(_joined(tk, arm, self._fired_at(tk, alert)))

    # ------------------------------------------------------------ build and record
    def _build(
        self,
        c: AlertCandidate,
        tier: Tier,
        deferred: bool,
        exempt: bool,
        now: datetime,
        trace: list[str],
    ) -> Alert:
        if c.kind is AlertKind.MARKET_WIDE:
            word = "up" if c.direction is Direction.UP else "down"
            reason = f"Market-wide move: {', '.join(c.members)} {word} together."
            status = ReasonStatus.NO_CATALYST
        elif c.story_id is None:
            reason, status = NO_CLEAR_NEWS_TEXT, ReasonStatus.NO_CATALYST
        else:
            reason, status = "Summary pending.", ReasonStatus.PENDING
        has_news_ref = c.news_ref_price is not None and c.news_ref_time is not None
        alert = Alert(
            id="pending",
            tier=tier,
            kind=c.kind,
            priority=c.priority,
            tickers=list(c.tickers or (c.ticker,)),
            story_id=c.story_id if c.kind is not AlertKind.MARKET_WIDE else None,
            session_day=c.session_day,
            move_pct=c.move_day,
            ref_price=c.ref_price,
            reference_type=c.reference_type,
            ref_time=c.ref_time,
            move_since_news_pct=c.move_since_news,
            news_ref_price=c.news_ref_price if has_news_ref else None,
            news_ref_time=c.news_ref_time if has_news_ref else None,
            price=c.price,
            session=c.session,
            extended=c.extended,
            price_stale=c.price_stale,
            direction=c.direction,
            window_start=c.window_start,
            confidence=c.confidence,
            corroboration=c.corroboration,
            reason=reason,
            reason_status=status,
            score=c.score,
            ladder_level=None if c.kind is AlertKind.MARKET_WIDE else c.ladder_level,
            arm=c.arm,
            members=list(c.members),
            deferred=deferred,
            hourly_cap_exempt=exempt,
            prev_close_price=c.prev_close_price,
            move_prev_close_pct=c.move_prev_close,
            gate_trace=[*trace, f"tier:{tier.value}"],
            created_at=now,
            updated_at=now,
            is_backfill=c.is_backfill,
        )
        if alert.kind is AlertKind.MARKET_WIDE:
            # The first insert can be the only durable copy. Capture the
            # founding crossings before composition or any further polls.
            arms = {t: self.ladders[t].arm if t in self.ladders else 0 for t in alert.members}
            if any(arms.values()):
                alert.gate_trace.append(_PEER_ARMS + json.dumps(arms, sort_keys=True))
        alert.id = "al_" + sha1_hex(alert.dedupe_key)[:20]
        return alert

    def _fire_ladder(
        self, lad: _Ladder, level: int, d: str, alert_id: str, arm: int | None = None
    ) -> None:
        if level == DIGEST_ROW_LEVEL:
            lad.digest_dirs.add(d)
            return
        lad.ladder_dirs.add(d)
        arm = lad.arm if arm is None else arm
        for r in self.rungs:
            if r <= level:
                lad.fired.add((r, d, arm))
                lad.alert_ids.setdefault((r, d, arm), alert_id)

    def recover_group(self, group: Alert) -> None:
        """Import a late offline group only if live gates have not superseded it."""
        if group.session_day != self.day or group.id in self.alerts:
            return
        members = set(group.members)
        if any(
            a.created_at >= group.created_at and members.intersection(a.tickers)
            for a in self.alerts.values()
        ):
            return
        self._record(group, late_group=True)

    def _recover_crossings(self, group: Alert, members: list[str], direction: str) -> None:
        arms = original_peer_arms(group)
        for tag in group.gate_trace:
            if tag.startswith(_JOIN_ARM):
                ticker, arm = json.loads(tag.removeprefix(_JOIN_ARM))
                arms[ticker] = arm
        for tk in members:
            # Seed missing state only. A drained reset may be unavailable
            # offline, so never reserve a future arm on a live ladder.
            arm = arms.get(tk, 0)
            lad = self.ladders.setdefault(tk, _Ladder(arm=arm))
            if arm > lad.arm:
                continue
            if lad.ref_type is None:
                lad.ref_type = group.reference_type.value
            if lad.ref_type == group.reference_type.value:
                self._fire_ladder(lad, self.first_rung, direction, group.id, arm)

    def _record(
        self,
        alert: Alert,
        c: AlertCandidate | None = None,
        *,
        late_group: bool = False,
    ) -> None:
        """Remember a new (or stored, on rebuild) alert in every piece of gate state."""
        self.keys.add(alert.dedupe_key)
        self.alerts[alert.id] = alert
        d = alert.direction.value if alert.direction is not None else None
        if alert.kind is AlertKind.MARKET_WIDE and d is not None:
            assert alert.window_start is not None
            members = list(alert.members or alert.tickers)
            self.groups[d] = _Group(d, alert.window_start, alert.id, members)
            if c is not None:
                lad = self._lad(c.ticker)
                alert.gate_trace.append(_joined(c.ticker, lad.arm, alert.created_at))
                self._fire_ladder(lad, self.first_rung, d, alert.id)
            elif late_group:
                self._recover_crossings(alert, members, d)
            else:  # rebuild: a group only covers the first step, each member on its own arm
                joins = _joins(alert)
                # A member with a line fired on the arm it names. In a row an earlier
                # version made, a member without one counts as delivered (see
                # ``rebuild_from_alerts``), never as re-armed.
                dated = _dated_from_the_start(alert, joins)
                for tk in dict.fromkeys([*members, *joins]):
                    lad = self._lad(tk)
                    # Replaying a group is not a live bell crossing. A
                    # post-bell individual row can already have fallen
                    # back to the previous close on an earlier restart.
                    if alert.reference_type is ReferenceType.SESSION_CLOSE and any(
                        (row := self.alerts.get(aid)) is not None
                        and row.created_at > self.calendar.previous_regular_close(alert.created_at)
                        for aid in lad.alert_ids.values()
                    ):
                        lad.ref_type = alert.reference_type.value
                    else:
                        self._set_reference(tk, lad, alert.reference_type)
                    if tk.upper() not in joins:
                        if dated:
                            # A member without a line in a row this version made: as main
                            # rebuilds it, the group covers its first step [H1, O-71(f)].
                            self._fire_ladder(lad, self.first_rung, d, alert.id)
                        else:
                            self._group_rows.append((alert, tk, self._arm_so_far(tk, d)))
                        continue
                    arm = joins[tk.upper()][0]
                    lad.arm = max(lad.arm, arm)
                    self._fire_ladder(lad, self.first_rung, d, alert.id, arm)
        elif alert.ladder_level is not None and d is not None:
            lad = self._lad(alert.tickers[0])
            # rebuild from stored rows: the arm comes from the row [O-51]. Not from the
            # 2.5% digest row: it fires once per direction and day whatever the arm, so
            # one made on a raised arm must not keep that arm in use after recovery.
            if c is None and alert.ladder_level != DIGEST_ROW_LEVEL:
                lad.arm = max(lad.arm, alert.arm)
                lad.ref_type = alert.reference_type.value
            self._fire_ladder(lad, alert.ladder_level, d, alert.id, alert.arm)
        self._record_rest(alert)

    def _record_rest_story(self, alert: Alert) -> None:
        """Story bookkeeping only (no budget count): used when a story attaches to an
        alert that was already counted."""
        if alert.story_id is None:
            return
        for story_id in _stories_told(alert):
            st = self.stories.setdefault(story_id, _StoryState())
            rank = TIER_RANK[alert.tier]
            if rank >= st.rank:
                st.rank = rank
                st.alert_id = alert.id
            if alert.tier is Tier.INTERRUPT:
                st.max_ladder = max(
                    st.max_ladder, alert.ladder_level or 0, self.rung_of(_seen_move(alert))
                )
        self.story_alerts[alert.id] = alert

    def _record_rest(self, alert: Alert, *, today: bool = True) -> None:
        if alert.story_id is not None:
            st = self.stories.setdefault(alert.story_id, _StoryState())
            if alert.kind in NEWS_CONDITIONS:
                st.conds.add(alert.kind.value)
            rank = TIER_RANK[alert.tier]
            if st.rank >= 0 and rank > st.rank and alert.tier is Tier.INTERRUPT:
                st.upgraded = True
            if rank >= st.rank:
                st.rank = rank
                st.alert_id = alert.id
            if alert.tier is Tier.INTERRUPT:
                st.max_ladder = max(
                    st.max_ladder, alert.ladder_level or 0, self.rung_of(_seen_move(alert))
                )
                if st.digested_at is not None:
                    st.baseline = max(st.baseline or 0, self.rung_of(_seen_move(alert)))
            at = alert.delivered.get(DIGEST_DELIVERED)
            if at is not None and (st.digested_at is None or at > st.digested_at):
                # rebuild: the digest builder stamped this row, so the carry-over rule
                # survives a restart [O-41, O-63]
                st.digested_at = at
                st.digested_level = max(alert.ladder_level or 0, self.rung_of(_seen_move(alert)))
                st.baseline = None
            if alert.deferred and alert.tier is Tier.DIGEST_PRIORITY:
                until = self.quiet.next_work_start(alert.created_at)
                if st.deferred_until is None or until > st.deferred_until:
                    st.deferred_id, st.deferred_until = alert.id, until
            self._record_rest_story(alert)  # and the story it named first, after a restart
        if alert.tier is Tier.INTERRUPT and today:
            self.interrupts.append(alert.created_at)
            for tk in alert.tickers:
                prev = self.last_interrupt.get(tk.upper())
                if prev is None or alert.created_at >= prev[0]:
                    self.last_interrupt[tk.upper()] = (alert.created_at, alert.priority)

    # ------------------------------------------------------------ store helpers
    async def submit(self, candidate: AlertCandidate, now: datetime, store: Store) -> GateResult:
        """``apply`` plus the store backstop: a new alert is kept only if
        ``Store.add_alert`` accepts its dedupe key; an update is written back."""
        res = self._apply(candidate, now)
        if res.alert is None:
            return self._commit(candidate, res)
        try:
            if res.action == "new":
                if not await store.add_alert(res.alert):
                    log.info("gates.dedupe_store", key=res.alert.dedupe_key)
                    return GateResult("drop", None, [*res.trace, "dedupe:store has key"])
            elif res.action == "update":
                try:
                    await store.update_alert(res.alert)
                except KeyError:
                    # An interrupted insert can leave only the gate row. The
                    # update still attaches the story and seeds event-log replay.
                    log.warning("gates.update_missing", alert_id=res.alert.id)
        except AlertKeyConflict:
            log.info("gates.dedupe_store", key=res.alert.dedupe_key)
            return GateResult("drop", None, [*res.trace, "dedupe:store has key"])
        except (asyncio.CancelledError, Exception):
            # Main counted this attempt before awaiting the store. Keep that
            # gate history on interruption without recording a delivery.
            self._commit(candidate, res)
            raise
        return self._commit(candidate, res)

    async def rebuild(self, store: Store, now: datetime) -> int:
        """Rebuild from today's stored alerts plus the last 24 h of story alerts, so an
        overnight story keeps its one-per-story, digested and O-66 state across the 04:00 ET
        reset even without a snapshot (PR #19 review)."""
        day = self.calendar.session_day(now)
        today = await store.alerts_on(day)
        recent = await store.alerts(since=now - TOLD_LOOKBACK, limit=100_000)
        for a in recent:
            if (at := a.delivered.get(DIGEST_DELIVERED)) is not None:
                self.mark_told(a, at)
        recent = [a for a in recent if a.created_at >= now - STORY_REBUILD_LOOKBACK]
        seen = {a.id for a in today}
        alerts = today + [a for a in recent if a.id not in seen and a.story_id is not None]
        rec = await store.get_ingest_state(ARMS_KEY)
        if self.day == day:
            # Mongo's reset dates join what a surviving local source (a snapshot, the
            # running engine) holds for today. With every local source lost they are not
            # used: that case is left as it was, for the owner to decide (PR #25 round 9).
            self.merge_history(day, resets=self.resets_from_record(rec, day).items())
        self.rebuild_from_alerts(
            alerts,
            day,
            arms=self.arms_from_record(rec, day),
            counted_resets=self.counted_resets_from_record(rec, day),
        )
        return len(alerts)

    def rebuild_from_alerts(
        self,
        alerts: Iterable[Alert],
        session_day: date,
        *,
        arms: dict[str, int] | None = None,
        counted_resets: dict[str, int] | None = None,
    ) -> None:
        """Join stored alerts of ``session_day`` with what the gates already hold for that
        day (a running engine, or a restored snapshot): ladder steps, arms, one-per-story,
        budgets and groups (ARCH 3.2 step 2) [O-38, O-41].

        Every alert kind goes through here, at start and at each Mongo recovery. It is a
        union: a step, hold or peer crossing the gates knew before stays known, whatever
        the stored rows say. A market-wide row dates each member's step and names its arm
        (``member joined`` in its trace), so its steps are restored like single ones."""
        # arm counters are the max of: state already held for this day (restored snapshot),
        # the persisted ``gates:arms`` record, and the stored alerts [review #18 item 3]
        keep = dict(arms or {})
        before: dict[str, _Ladder] = {}
        switched: set[str] = set()
        waiting, split_holds, peer_cross = self.holds, self.split_holds, self.peer_cross
        same_day = self.day == session_day
        if same_day:
            before = self.ladders
            for tk, lad in self.ladders.items():
                keep[tk] = max(keep.get(tk, 0), lad.arm)
                if lad.ref_type == ReferenceType.SESSION_CLOSE.value:
                    switched.add(tk)
        self._reset_day(session_day)
        if same_day:  # known only to the engine that saw them: stored rows cannot say
            self.holds, self.split_holds, self.peer_cross = waiting, split_holds, peer_cross
        if self.history_day != session_day:
            self.history_day, self.standing, self.resets = session_day, {}, {}
        for a in self.story_alerts.values():
            self.alerts[a.id] = a
            self.keys.add(a.dedupe_key)
        for a in sorted(alerts, key=lambda x: x.created_at):
            if a.session_day != session_day:
                if a.story_id is None:
                    continue
                # an earlier day's story alert: story state only (one alert per story,
                # digested, O-66 conditions); no ladder steps or budget for today
                self.keys.add(a.dedupe_key)
                self.alerts[a.id] = a
                self._record_rest(a, today=False)
                continue
            self._record(a)
        for tk, arm in keep.items():
            lad = self._lad(tk)
            if tk in switched and lad.arm < arm:
                # The snapshot can be after the bell but before the first post-market
                # alert. Do not count the switch a second time on the next live poll.
                self._set_reference(tk, lad, ReferenceType.SESSION_CLOSE)
            lad.arm = max(lad.arm, arm)
        for tk, old in before.items():
            lad = self._lad(tk)
            lad.fired |= old.fired
            lad.carried |= old.carried & lad.fired
            for step, alert_id in old.alert_ids.items():
                lad.alert_ids.setdefault(step, alert_id)
        for a, tk, arm_then in self._group_rows:  # a member that joined before joins were dated
            assert a.direction is not None
            lad = self._lad(tk)
            known = [step[2] for step, i in sorted(lad.alert_ids.items()) if i == a.id]
            if known:  # a snapshot or the running engine knows the arm of this step
                self._fire_ladder(lad, self.first_rung, a.direction.value, a.id, known[0])
                continue
            # Its arm is not in the row. It is delivered and in force (today's arm) unless
            # a recorded reset has ended it:
            # - a reset dated after the latest time the step can have fired: it moved the
            #   arm on, once, so the step goes on the arm before. Reading the same reset
            #   again changes nothing [O-51];
            # - a record of ``main``, which counts resets without dating them: the step is
            #   on the arm the earlier rows of the ticker had reached, as main reads its
            #   own rows, and a counter above that is a reset that came after it.
            reset = self.resets.get(tk.upper())
            if reset is not None and self._fired_at(tk, a) < reset:
                arm = max(lad.arm - 1, 0)
            elif reset is None and (counted_resets or {}).get(tk.upper(), 0) > arm_then:
                arm = arm_then
            else:
                arm = lad.arm
            self._fire_ladder(lad, self.first_rung, a.direction.value, a.id, arm)
        self._group_rows = []
        for tk in list(self.ladders):
            self.carry_live_steps(tk)
        log.info("gates.rebuilt", session_day=session_day.isoformat(), alerts=len(self.keys))

    def prune(self, now: datetime, open_stories: Collection[str]) -> list[str]:
        """Forget story alerts that can no longer matter, or the snapshot and every rebuild
        grow for ever: older than ``STORY_KEEP``, the story closed, the row delivered. An open
        story keeps its state (one alert per story) and an undelivered row stays, whatever
        their age. The store still refuses a used dedupe key. Returns the alert ids."""
        gone = [
            a
            for a in self.story_alerts.values()
            if now - max(a.created_at, a.updated_at) > STORY_KEEP
            and (a.tier is Tier.INTERRUPT or a.delivered)
            and not set(_stories_told(a)) & set(open_stories)
        ]
        for a in gone:
            del self.story_alerts[a.id]
            self.alerts.pop(a.id, None)
            self.keys.discard(a.dedupe_key)
        if gone:
            keep = {s for a in self.story_alerts.values() for s in _stories_told(a)}
            for sid in {s for a in gone for s in _stories_told(a)} - keep:
                self.stories.pop(sid, None)
            log.info("gates.pruned", alerts=len(gone), kept=len(self.story_alerts))
        return [a.id for a in gone]

    # ------------------------------------------------------------ snapshot
    def state_snapshot(self) -> dict[str, Any]:
        return {
            "version": SNAPSHOT_VERSION,
            "day": None if self.day is None else self.day.isoformat(),
            "ladders": {
                tk: {
                    "arm": lad.arm,
                    "fired": sorted([lvl, d, arm] for lvl, d, arm in lad.fired),
                    "digest_dirs": sorted(lad.digest_dirs),
                    "ladder_dirs": sorted(lad.ladder_dirs),
                    "alert_ids": [[lvl, d, arm, i] for (lvl, d, arm), i in lad.alert_ids.items()],
                    "carried": sorted([lvl, d, arm] for lvl, d, arm in lad.carried),
                    "ref_type": lad.ref_type,
                }
                for tk, lad in self.ladders.items()
            },
            "holds": {
                tk: [h.level, h.direction, _iso(h.observed_at), h.polls]
                for tk, h in self.holds.items()
            },
            "split_holds": sorted(self.split_holds),
            "interrupts": [t.isoformat() for t in self.interrupts],
            "last_interrupt": {
                tk: [t.isoformat(), p] for tk, (t, p) in self.last_interrupt.items()
            },
            "groups": {
                d: [g.window_start.isoformat(), g.alert_id, g.members]
                for d, g in self.groups.items()
            },
            "peer_cross": {
                tk: [s, t.isoformat(), ref.value] for tk, (s, t, ref) in self.peer_cross.items()
            },
            "keys": sorted(self.keys),
            "alerts": [a.model_dump(mode="json") for a in self.alerts.values()],
            "stories": {
                sid: [
                    st.rank,
                    st.alert_id,
                    st.max_ladder,
                    st.upgraded,
                    _iso(st.digested_at),
                    st.digested_level,
                    st.baseline,
                    st.deferred_id,
                    _iso(st.deferred_until),
                    sorted(st.conds),
                ]
                for sid, st in self.stories.items()
            },
            "story_alerts": [a.model_dump(mode="json") for a in self.story_alerts.values()],
            "told": {
                tk: {d: [lvl, ref, at.isoformat()] for d, (lvl, ref, at) in dirs.items()}
                for tk, dirs in self.told.items()
            },
        }

    def restore(self, data: dict[str, Any]) -> None:
        if data.get("version") != SNAPSHOT_VERSION:
            log.warning("gates.snapshot_version", got=data.get("version"))
            return
        self._reset_day(date.fromisoformat(data["day"]) if data.get("day") else None)
        for tk, raw in (data.get("ladders") or {}).items():
            lad = self._lad(tk)
            lad.arm = int(raw["arm"])
            lad.fired = {(int(lvl), str(d), int(arm)) for lvl, d, arm in raw["fired"]}
            lad.digest_dirs = set(raw["digest_dirs"])
            lad.ladder_dirs = set(raw["ladder_dirs"])
            lad.alert_ids = {
                (int(lv), str(d), int(arm)): str(i) for lv, d, arm, i in raw["alert_ids"]
            }
            carried = {(int(lv), str(d), int(arm)) for lv, d, arm in raw.get("carried") or []}
            lad.carried = carried & lad.fired
            lad.ref_type = raw.get("ref_type")
        for tk, (lvl, d, obs, polls) in (data.get("holds") or {}).items():
            self.holds[tk] = _Held(int(lvl), str(d), _dt(obs), int(polls))
        self.split_holds = set(data.get("split_holds") or [])
        self.interrupts = [datetime.fromisoformat(t) for t in data.get("interrupts") or []]
        self.last_interrupt = {
            tk: (datetime.fromisoformat(t), int(p))
            for tk, (t, p) in (data.get("last_interrupt") or {}).items()
        }
        self.groups = {
            d: _Group(d, datetime.fromisoformat(ws), str(aid), list(members))
            for d, (ws, aid, members) in (data.get("groups") or {}).items()
        }
        for tk, raw in (data.get("peer_cross") or {}).items():
            # Older snapshots stored the reference only on the ticker's ladder.
            ref = raw[2] if len(raw) > 2 else self._lad(tk).ref_type
            if ref is not None:
                self.peer_cross[tk] = (
                    int(raw[0]),
                    datetime.fromisoformat(raw[1]),
                    ReferenceType(ref),
                )
        self.keys = set(data.get("keys") or [])
        self.alerts = {}
        for raw in data.get("alerts") or []:
            a = Alert.model_validate(raw)
            self.alerts[a.id] = a
        self.story_alerts = {}
        for raw in data.get("story_alerts") or []:
            a = self.alerts.get(raw["id"]) or Alert.model_validate(raw)
            self.story_alerts[a.id] = a
        self.told = {
            tk: {d: (int(v[0]), float(v[1]), datetime.fromisoformat(v[2])) for d, v in dirs.items()}
            for tk, dirs in (data.get("told") or {}).items()
        }
        self.stories = {}
        for sid, raw in (data.get("stories") or {}).items():
            rank, aid, mx, up, dig, dlvl, base = raw[:7]
            did, duntil = (raw[7], raw[8]) if len(raw) > 7 else (None, None)
            conds = set(raw[9]) if len(raw) > 9 else set()
            self.stories[sid] = _StoryState(
                int(rank), aid, int(mx), bool(up), _dt(dig), dlvl, base, did, _dt(duntil), conds
            )


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat()
