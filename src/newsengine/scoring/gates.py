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
    DealDigest,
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
OBSERVATION_CROSSING = "observation:crossing="
ARMS_KEY = "gates:arms"  # IngestState row holding today's arm counters
STORY_REBUILD_LOOKBACK = timedelta(hours=24)
NEWS_CONDITIONS = frozenset({AlertKind.EARLY_MOVE, AlertKind.CRITICAL_NEWS})  # O-66
DIGEST_DELIVERED = "digest"  # Alert.delivered key the digest builder stamps (P6b)
DEAL_DELIVERED = "deal_digest"  # separate O-41 timestamp for the other ordinary report
SUPERSEDED = "superseded"  # the story was pushed, nothing to deliver


@dataclass
class GateResult:
    action: GateAction
    alert: Alert | None
    trace: list[str]
    deferred_update: bool = False
    group_join: bool = False
    story_attachment: bool = False
    shared_digest: bool = False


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

    def digest_levels(
        self, rows: list[Alert], superseded: list[Alert], pushed: set[str]
    ) -> dict[str, int]:
        """O-41 uses each ordinary report's own step, even for one rendered deal."""
        levels: dict[str, int] = {}
        ordinary = {row.gate_story_id for row in [*rows, *superseded]}
        hidden = {row.id for row in superseded}
        for row in [*rows, *superseded]:
            sid = row.gate_story_id
            if sid is None:
                continue
            shared = row.deal_digest
            row.deal_digest = None
            if (
                sid not in pushed
                and DIGEST_DELIVERED not in row.delivered
                and SUPERSEDED not in row.delivered
            ):
                levels[sid] = max(
                    levels.get(sid, 0), row.ladder_level or 0, self.rung_of(row.move_pct)
                )
                # A push for the other voice can hide this entry from the digest.
                if row.id in hidden:
                    row.deal_digest = DealDigest(sid, levels[sid])
            # A plain digest row may also stand for the other ordinary
            # report. Its own row takes precedence if the deal later split.
            if shared and shared.story_id not in pushed and shared.story_id not in ordinary:
                row.deal_digest = shared
                levels[shared.story_id] = shared.level
        return levels

    def note_delivered(self, row: Alert) -> None:
        """Keep the first stamp and clear obsolete peer levels on subsequent wakes."""
        for a in (self.alerts.get(row.id), self.story_alerts.get(row.id)):
            if a is not None:
                a.delivered = {**row.delivered, **a.delivered}
                a.deal_digest = row.deal_digest
        self._record_shared_digest(row)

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
        elif res.shared_digest and res.alert is not None:
            self.alerts[res.alert.id] = self.story_alerts[res.alert.id] = res.alert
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
                    existing.story_id = c.deal_id or c.story_id
                    existing.deal_peer_id = c.story_id if c.deal_id else None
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
            existing = self.story_alerts.get(alert.id)
            if (
                alert.tier is Tier.DIGEST
                and existing is not None
                and c.story_id is not None
                and (c.deal_id or existing.deal_peer_id)
                and existing.gate_story_id != c.story_id
                and existing.deal_digest is None
            ):
                # Replace the second ordinary digest insert with the same
                # outbox operation on the shared row. Its first observed
                # step must survive a restart before the next digest.
                row = existing.model_copy(deep=True)
                row.deal_digest = DealDigest(
                    c.story_id, self.rung_of(alert.move_pct), alert.deferred or alert.is_backfill
                )
                row.updated_at = now
                return GateResult("update", row, [*trace, "digest:shared deal"], shared_digest=True)
            return GateResult("drop", None, [*trace, "dedupe:key exists"])

        return GateResult("new", alert, alert.gate_trace)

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
        if c.move_day and (fallback or abs(c.move_day) > abs(row.move_pct or 0.0)):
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
            story_id=(c.deal_id or c.story_id) if c.kind is not AlertKind.MARKET_WIDE else None,
            deal_peer_id=c.story_id if c.deal_id else None,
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
                    # Replaying a group is not a live bell crossing. A
                    # post-bell individual row can already have fallen
                    # back to the previous close on an earlier restart.
                    if alert.reference_type is ReferenceType.SESSION_CLOSE and any(
                        self.alerts[aid].created_at
                        > self.calendar.previous_regular_close(alert.created_at)
                        for aid in lad.alert_ids.values()
                    ):
                        lad.ref_type = alert.reference_type.value
                    else:
                        self._set_reference(tk, lad, alert.reference_type)
                    self._fire_ladder(lad, self.first_rung, d, alert.id)
        elif alert.ladder_level is not None and d is not None:
            lad = self._lad(alert.tickers[0])
            if c is None:  # rebuild from stored rows: the arm comes from the row [O-51]
                lad.arm = max(lad.arm, alert.arm)
                lad.ref_type = alert.reference_type.value
            self._fire_ladder(lad, alert.ladder_level, d, alert.id, alert.arm)
        self._record_rest(alert)

    def _record_rest_story(self, alert: Alert) -> None:
        """Story bookkeeping only (no budget count): used when a story attaches to an
        alert that was already counted."""
        if alert.gate_story_id is None:
            return
        st = self.stories.setdefault(alert.gate_story_id, _StoryState())
        rank = TIER_RANK[alert.tier]
        if rank >= st.rank:
            st.rank = rank
            st.alert_id = alert.id
        if alert.tier is Tier.INTERRUPT:
            st.max_ladder = max(
                st.max_ladder, alert.ladder_level or 0, self.rung_of(alert.move_pct)
            )
        self.story_alerts[alert.id] = alert

    def _record_shared_digest(self, alert: Alert) -> None:
        # Only a delivered row covers the peer. If the deal splits before
        # the wake, each report can still earn its own digest entry.
        shared = alert.deal_digest
        at = alert.delivered.get(DEAL_DELIVERED)
        if shared is None or at is None:
            return
        peer = self.stories.setdefault(shared.story_id, _StoryState())
        peer.rank = max(peer.rank, TIER_RANK[Tier.DIGEST])
        if peer.digested_at is None or at > peer.digested_at:
            self.mark_digested(shared.story_id, shared.level, at)

    def _record_rest(self, alert: Alert, *, today: bool = True) -> None:
        if alert.gate_story_id is not None:
            st = self.stories.setdefault(alert.gate_story_id, _StoryState())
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
                    st.max_ladder, alert.ladder_level or 0, self.rung_of(alert.move_pct)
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
        self._record_shared_digest(alert)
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
