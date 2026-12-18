"""Alert gates: the state machine between a candidate and a pushed alert (ARCH 10.3)
[O-13, O-24, O-32, O-38, O-40, O-41, O-47, O-49, O-50, O-51].

Order (each gate can stop the candidate or lower its tier)::

    ladder state   a ladder level already fired in this arm -> drop (or update when a story
                   now attaches to a price-only alert); the 2.5% DIGEST row fires once per day
                   and direction, and never after a ladder step in that direction
    split guard    >= 40% or a split-like ratio with no story -> hold until a 2nd source
                   confirms [O-32]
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

import json
from collections.abc import Callable, Iterable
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
from newsengine.scoring.decide import effective_ladder, rearm_below
from newsengine.scoring.split_guard import SplitGuard
from newsengine.store.base import AlertKeyConflict, Store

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
ARMS_KEY = "gates:arms"  # IngestState row holding today's arm counters
STORY_REBUILD_LOOKBACK = timedelta(hours=24)
NEWS_CONDITIONS = frozenset({AlertKind.EARLY_MOVE, AlertKind.CRITICAL_NEWS})  # O-66
DIGEST_DELIVERED = "digest"  # Alert.delivered key the digest builder stamps (P6b)
# Persist hidden group participants for cooldown replay, including a store-only restart.
GROUP_COOLDOWN = "market_wide:cooldown:"
GROUP_PENDING = "market_wide:pending:"
GROUP_STEP = "market_wide:step:"


@dataclass
class GateResult:
    action: GateAction
    alert: Alert | None
    trace: list[str]
    deferred_update: bool = False
    group_join: bool = False
    story_attachment: bool = False


@dataclass
class _Ladder:
    arm: int = 0
    fired: set[tuple[int, str, int]] = field(default_factory=set)  # (level, direction, arm)
    digest_dirs: set[str] = field(default_factory=set)  # 2.5% row fired today, per direction
    ladder_dirs: set[str] = field(default_factory=set)  # any ladder step fired today
    alert_ids: dict[tuple[int, str, int], str] = field(default_factory=dict)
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
        self.stories: dict[str, _StoryState] = {}
        self.story_alerts: dict[str, Alert] = {}  # story alerts survive the day reset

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

    def _roll(self, now: datetime) -> None:
        day = self.calendar.session_day(now)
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
        if previous is None or previous == lad.ref_type:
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
            current = [f for f in lad.fired if f[2] == lad.arm and f[0] >= self.first_rung]
            if current:
                lad.arm += 1
                rearmed = True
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

    async def observe_persist(
        self, ticker: str, state: PriceState, now: datetime, store: Store
    ) -> bool:
        """``observe`` plus a write of the arm counters when the ticker re-armed."""
        rearmed = self.observe(ticker, state, now)
        if rearmed:
            await store.set_ingest_state(self.arm_record(now))
        return rearmed

    def arm_record(self, now: datetime) -> IngestState:
        """Today's arm counters as a small key-value record (``gates:arms``)."""
        arms = {tk: lad.arm for tk, lad in self.ladders.items() if lad.arm}
        day = None if self.day is None else self.day.isoformat()
        return IngestState(
            key=ARMS_KEY, last_success=now, cursor=json.dumps({"day": day, "arms": arms})
        )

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
            self.peer_cross[ticker] = (sign, at, reference)

    def _same_reference(self, group: _Group, c: AlertCandidate) -> bool:
        """A market-wide group is one move against one reference. A group formed before the
        bell (previous close) never takes in an after-hours move measured from today's
        close, and the other way round [O-76]."""
        alert = self.alerts.get(group.alert_id)
        return alert is None or alert.reference_type is c.reference_type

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
        # Only accepted rows belong in the budget, ladders and restorable snapshot.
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
            # Install the exact observation persisted by the store, only after acceptance.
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
                return GateResult(
                    "drop", None, [*trace, f"ladder:{c.ladder_level} arm {lad.arm} fired"]
                )

        # ---- split guard [O-32]
        released = False
        if c.price is not None and c.origin != "market_wide":
            verdict = self.split.check(
                ticker,
                c,
                has_story=c.story_id is not None,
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

        # ---- provisional reference [O-50]
        if c.kind is AlertKind.PRICE_ONLY and c.ref_provisional:
            return GateResult("hold", None, [*trace, "ref:provisional, price-only held"])

        # ---- price-only hold [O-40]
        if (
            is_price_interrupt
            and direction is not None
            and not released
            and self.hold_polls > 0
            and not c.is_backfill
        ):
            res = self._hold(ticker, c, direction, trace)
            if res is not None:
                return res
            trace.append("hold:released")

        if is_price_interrupt and direction is not None:
            if c.ladder_level is not None and c.ladder_level > self.first_rung:
                trace.append("peers:skipped, escalation step")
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
                    c = self._market_wide(c, direction, peers, now, trace)
                    trace.append(f"market_wide:{'+'.join(c.members)}")
                    trace.extend(GROUP_COOLDOWN + tk for tk in peers if tk not in c.members)
                else:
                    trace.append("peers:calm")

        # ---- one alert per story [O-41]
        if c.story_id is not None:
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

        # a DIGEST row made outside the work window (or from backfill) waits for the next
        # digest like a deferred interrupt, so it counts as pending [O-16, O-47]
        if tier is Tier.DIGEST and (c.is_backfill or self.quiet.is_quiet(now)):
            deferred = True
            trace.append("window:digest row outside work hours, deferred")

        # ---- per-ticker cooldown [O-13, O-24]
        if tier is Tier.INTERRUPT:
            tier, exempt_used = self._interrupt_limits(c, now, trace)

        # Decide the headline's tier first. If a group already presented
        # the step, keep the headline and omit only its duplicate rung.
        if (
            c.kind is AlertKind.NEWS_AND_MOVE
            and c.origin == "ladder"
            and c.ladder_level is not None
            and direction is not None
            and (current := self.groups.get(direction.value)) is not None
            and ticker in current.members
            and now - current.window_start <= self.mw_window
            and self._same_reference(current, c)
            and self._same_step(c.ladder_level, self.alerts[current.alert_id].created_at, now)
            and self._uncovered_arm(lad, current)
        ):
            trace.append(GROUP_STEP + str(c.ladder_level))
            # Digest ranking and carry-over still need the observed move.
            # Hide the percentage only when rendering the winning item.
            c = c.with_(ladder_level=None, move_day=None if tier is Tier.INTERRUPT else c.move_day)
        alert = self._build(c, tier, deferred, exempt_used, now, trace)

        # ---- dedupe [O-38]
        if alert.dedupe_key in self.keys:
            return GateResult("drop", None, [*trace, "dedupe:key exists"])

        return GateResult("new", alert, alert.gate_trace)

    def capped_company_move(self, rows: list[AlertCandidate], now: datetime) -> bool:
        """Only a capped company step may wait for a same-poll group [O-71(f)].

        Preserve watchlist order for every potential push, including a
        separate news interrupt that can bypass the ladder's cooldown.
        """
        if not rows:
            return False
        move = rows[0]
        if (
            move.kind is not AlertKind.NEWS_AND_MOVE
            or move.ladder_level != self.first_rung
            or self.quiet.is_quiet(now)
        ):
            return False
        return all(
            row.tier is not Tier.INTERRUPT
            or self._interrupt_limits(row, now, [])[0] is not Tier.INTERRUPT
            for row in rows
        )

    def _interrupt_limits(
        self, c: AlertCandidate, now: datetime, trace: list[str]
    ) -> tuple[Tier, bool]:
        tier = Tier.INTERRUPT
        exempt_used = False
        if c.kind is not AlertKind.MARKET_WIDE:
            last = self.last_interrupt.get(c.ticker.upper())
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
        return tier, exempt_used

    def _next_hold(self, ticker: str, c: AlertCandidate, direction: Direction) -> _Held | None:
        """Compute the O-40 hold without consuming this observation twice."""
        d = direction.value
        held = self.holds.get(ticker)
        if held is None or held.direction != d:
            return _Held(c.ladder_level or 0, d, c.observed_at)
        obs, prev = c.observed_at, held.observed_at
        if obs is not None and (prev is None or obs > prev):
            polls = 0 if prev is not None and obs - prev > HOLD_MAX_GAP else held.polls + 1
            held = _Held(held.level, d, obs, polls)
        return held if held.polls < self.hold_polls else None

    def _hold(
        self, ticker: str, c: AlertCandidate, direction: Direction, trace: list[str]
    ) -> GateResult | None:
        held = self._next_hold(ticker, c, direction)
        if held is not None:
            self.holds[ticker] = held
            return GateResult("hold", None, [*trace, "hold:price_only, confirm poll"])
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
        if c.move_day is not None and abs(c.move_day) > abs(row.move_pct or 0.0):
            # The price and its comparisons are one observation. Update the paired news
            # reference together, including when it first becomes available [O-35, O-76].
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
                    "direction": direction_of(c.move_day),
                    "arm": c.arm if c.origin == "ladder" else row.arm,
                }
            )
        previous = self._recorded_step(row)
        if previous is not None and c.ladder_level is not None and c.ladder_level > previous:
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
            and c.move_day is not None
            and abs(c.move_day) >= self.breakthrough_pct
        )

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
            lvl = self.rung_of(c.move_day)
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
    def _uncovered_arm(self, lad: _Ladder, group: _Group) -> bool:
        """A group may present a ticker's first crossing only once, even after re-arm."""
        for (level, direction, arm), aid in lad.alert_ids.items():
            if level != self.first_rung or direction != group.direction or arm == lad.arm:
                continue
            prior = self.alerts.get(aid)
            if prior is not None and prior.created_at >= self.alerts[group.alert_id].created_at:
                return False
        return True

    def _same_step(self, level: int, created: datetime, now: datetime) -> bool:
        # One observation can cross both 3% and 4%. Its individual row
        # already presents that crossing. A later 4% move is a new step.
        return level == self.first_rung or (created == now and level < self.exempt_pct)

    def direct_crossing(self, c: AlertCandidate) -> bool:
        """A price-only peer about to deliver its first two rungs in one row.

        Its tier can still change with the hourly budget. Either way the
        individual row presents the crossing, even when the group goes first.
        """
        if (
            c.kind is not AlertKind.PRICE_ONLY
            or c.tier is not Tier.INTERRUPT
            or c.direction is None
            or c.ladder_level is None
            or not self.first_rung < c.ladder_level < self.exempt_pct
            or c.ref_provisional
        ):
            return False
        lad = self._lad(c.ticker)
        if (self.first_rung, c.direction.value, lad.arm) in lad.fired:
            return False
        verdict = self.split.check(c.ticker, c, False, c.second_source_confirms)
        return verdict == "release" or (
            verdict == "pass"
            and (self.hold_polls == 0 or self._next_hold(c.ticker, c, c.direction) is None)
        )

    def _individual_step(self, ticker: str, direction: Direction) -> Alert | None:
        lad = self._lad(ticker)
        # _fire_ladder keeps the first alert covering this rung. A direct
        # 4% crossing owns 3% too, however long its peers took to catch up.
        fired = lad.alert_ids.get((self.first_rung, direction.value, lad.arm))
        prior = self.alerts.get(fired) if fired else None
        if (
            prior is None
            or prior.ladder_level is None
            or (prior.ladder_level > self.first_rung and prior.ladder_level >= self.exempt_pct)
        ):
            return None
        # The digest skips rows for stories that already interrupted. Such
        # a row cannot stand in for a step in a later group.
        story = self.stories.get(prior.story_id) if prior.story_id else None
        if prior.tier is Tier.INTERRUPT or story is None or story.rank < TIER_RANK[Tier.INTERRUPT]:
            return prior
        return None

    def _market_wide(
        self,
        c: AlertCandidate,
        direction: Direction,
        peers: list[str],
        now: datetime,
        trace: list[str],
    ) -> AlertCandidate:
        leader = c.ticker.upper()
        # Count all eligible movers for formation and the 7% cap exemption.
        # Omit an already delivered individual step only from presentation.
        visible = [leader]
        upcoming = dict(c.individual_peers)
        for peer in peers:
            prior = self._individual_step(peer, direction)
            if prior is not None:
                if prior.tier is not Tier.INTERRUPT:
                    trace.append(f"{GROUP_PENDING}{prior.id}:{prior.ladder_level}")
            elif peer in upcoming:
                # The peer has no row ID yet. Its ticker, direction and
                # this poll's timestamp identify the upcoming crossing.
                trace.append(f"{GROUP_PENDING}{peer}:{upcoming[peer]}")
            else:
                visible.append(peer)
        members = tuple(visible)
        states = self.peers()
        moves = [c.move_day] + [self._adjusted_move(tk, states[tk]) for tk in peers if tk in states]
        top = max((m for m in moves if m is not None), key=abs, default=None)
        return c.with_(
            kind=AlertKind.MARKET_WIDE,
            origin="market_wide",
            story_id=None,
            corroboration=None,
            score=None,
            move_since_news=None,
            news_ref_price=None,
            news_ref_time=None,
            needs_summary=False,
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
        if ticker not in alert.members:
            alert.members.append(ticker)
        alert.tickers = list(alert.members)
        alert.updated_at = now
        alert.gate_trace.append(f"member joined {ticker}")
        return GateResult(
            "update", alert, [*trace, f"market_wide:joined by {ticker}"], group_join=True
        )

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

    def _recorded_step(self, alert: Alert) -> int | None:
        """The accepted step, including one presented on a group instead of this row."""
        if alert.ladder_level is None and alert.kind is AlertKind.NEWS_AND_MOVE:
            for level in self.rungs:
                if GROUP_STEP + str(level) in alert.gate_trace:
                    return level
        return alert.ladder_level

    def _record(self, alert: Alert, c: AlertCandidate | None = None) -> None:
        """Remember a new (or stored, on rebuild) alert in every piece of gate state."""
        self.keys.add(alert.dedupe_key)
        self.alerts[alert.id] = alert
        d = alert.direction.value if alert.direction is not None else None
        if alert.kind is AlertKind.MARKET_WIDE and d is not None:
            assert alert.window_start is not None
            members = list(alert.members or alert.tickers)
            self.groups[d] = _Group(d, alert.window_start, alert.id, members)
            if c is not None:
                self._fire_ladder(self._lad(c.ticker), self.first_rung, d, alert.id)
            else:  # rebuild: a group only covers the first step
                for tk in members:
                    lad = self._lad(tk)
                    self._set_reference(tk, lad, alert.reference_type)
                    self._fire_ladder(lad, self.first_rung, d, alert.id)
        elif d is not None and (level := self._recorded_step(alert)) is not None:
            lad = self._lad(alert.tickers[0])
            if c is None:  # rebuild from stored rows: the arm comes from the row [O-51]
                lad.arm = max(lad.arm, alert.arm)
                lad.ref_type = alert.reference_type.value  # rows are replayed in time order
            self._fire_ladder(lad, level, d, alert.id, alert.arm)
            if alert.ladder_level is None:
                # On replay replace the provisional link from the group.
                lad.alert_ids[level, d, alert.arm] = alert.id
        self._record_rest(alert)

    def _record_rest_story(self, alert: Alert) -> None:
        """Story bookkeeping only (no budget count): used when a story attaches to an
        alert that was already counted."""
        if alert.story_id is None:
            return
        st = self.stories.setdefault(alert.story_id, _StoryState())
        rank = TIER_RANK[alert.tier]
        if rank >= st.rank:
            st.rank = rank
            st.alert_id = alert.id
        if alert.tier is Tier.INTERRUPT:
            st.max_ladder = max(
                st.max_ladder, self._recorded_step(alert) or 0, self.rung_of(alert.move_pct)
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
                    st.max_ladder, self._recorded_step(alert) or 0, self.rung_of(alert.move_pct)
                )
                if st.digested_at is not None:
                    st.baseline = max(st.baseline or 0, self.rung_of(alert.move_pct))
            at = alert.delivered.get(DIGEST_DELIVERED)
            if at is not None and (st.digested_at is None or at > st.digested_at):
                # rebuild: the digest builder stamped this row, so the carry-over rule
                # survives a restart [O-41, O-63]
                st.digested_at = at
                st.digested_level = max(alert.ladder_level or 0, self.rung_of(alert.move_pct))
                st.baseline = None
            if alert.deferred and alert.tier is Tier.DIGEST_PRIORITY:
                until = self.quiet.next_work_start(alert.created_at)
                if st.deferred_until is None or until > st.deferred_until:
                    st.deferred_id, st.deferred_until = alert.id, until
            self.story_alerts[alert.id] = alert
        if alert.tier is Tier.INTERRUPT and today:
            self.interrupts.append(alert.created_at)
            participants = list(alert.tickers)
            if alert.kind is AlertKind.MARKET_WIDE:
                participants.extend(
                    entry.removeprefix(GROUP_COOLDOWN)
                    for entry in alert.gate_trace
                    if entry.startswith(GROUP_COOLDOWN)
                )
            for tk in participants:
                prev = self.last_interrupt.get(tk.upper())
                if prev is None or alert.created_at >= prev[0]:
                    self.last_interrupt[tk.upper()] = (alert.created_at, alert.priority)

    # ------------------------------------------------------------ store helpers
    async def submit(self, candidate: AlertCandidate, now: datetime, store: Store) -> GateResult:
        """``apply`` plus the store backstop: a new alert is kept only if
        ``Store.add_alert`` accepts its dedupe key; an update is written back."""
        res = self._apply(candidate, now)
        if res.action == "new" and res.alert is not None:
            if not await store.add_alert(res.alert):
                log.info("gates.dedupe_store", key=res.alert.dedupe_key)
                return GateResult("drop", None, [*res.trace, "dedupe:store has key"])
        elif res.action == "update" and res.alert is not None:
            try:
                await store.update_alert(res.alert)
            except AlertKeyConflict:
                log.info("gates.dedupe_store", key=res.alert.dedupe_key)
                return GateResult("drop", None, [*res.trace, "dedupe:store has key"])
            except KeyError:
                log.warning("gates.update_missing", alert_id=res.alert.id)
                return GateResult("drop", None, [*res.trace, "store:missing alert"])
        return self._commit(candidate, res)

    async def rebuild(self, store: Store, now: datetime) -> int:
        """Rebuild from today's stored alerts plus the last 24 h of story alerts, so an
        overnight story keeps its one-per-story, digested and O-66 state across the 04:00 ET
        reset even without a snapshot (PR #19 review)."""
        day = self.calendar.session_day(now)
        today = await store.alerts_on(day)
        recent = await store.alerts(since=now - STORY_REBUILD_LOOKBACK, limit=100_000)
        seen = {a.id for a in today}
        alerts = today + [a for a in recent if a.id not in seen and a.story_id is not None]
        arms = self.arms_from_record(await store.get_ingest_state(ARMS_KEY), day)
        self.rebuild_from_alerts(alerts, day, arms=arms)
        return len(alerts)

    def rebuild_from_alerts(
        self,
        alerts: Iterable[Alert],
        session_day: date,
        *,
        arms: dict[str, int] | None = None,
    ) -> None:
        """Restore ladder levels, arms, one-per-story, budgets and groups from stored alerts
        of ``session_day`` (ARCH 3.2 step 2) [O-38, O-41]."""
        # arm counters are the max of: state already held for this day (restored snapshot),
        # the persisted ``gates:arms`` record, and the stored alerts [review #18 item 3]
        keep = dict(arms or {})
        switched: set[str] = set()
        if self.day == session_day:
            for tk, lad in self.ladders.items():
                keep[tk] = max(keep.get(tk, 0), lad.arm)
                if lad.ref_type == ReferenceType.SESSION_CLOSE.value:
                    switched.add(tk)
        self._reset_day(session_day)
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
        log.info("gates.rebuilt", session_day=session_day.isoformat(), alerts=len(self.keys))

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
