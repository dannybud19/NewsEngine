"""Decider: the decision table, price rows only in P6a (ARCH 10.2, research 03 section 5.3).

``evaluate(ticker, now, price_state, stories)`` runs on every price poll (and, from P6b, on
every story update) and returns the candidates for that ticker:

- P2 ladder row: abs(move_day) has reached a ladder level (4, 7, 10 by default) on
  ``confirm_polls`` consecutive polls -> INTERRUPT candidate for the highest confirmed level.
  ``price_only`` with no story (template reason, no Claude call [O-15]); ``news_and_move`` when
  an open story for the ticker was seen in the last 60 min.
- P3 price row: abs(move_day) >= ``digest_pct`` (2.5%) confirmed and below the first ladder
  level -> DIGEST candidate (stored as an Alert row, never pushed).

Levels: ``trigger_pct`` is the first rung; ladder entries above it follow (default 4/7/10). In
PRE/POST the levels are multiplied by ``extended_price_multiplier`` (default 1.0) and the
candidate is labelled extended with low confidence [D-16, O-21].

Confirmation is counted here, per level, on distinct provider observations, with the same rule
as the PriceBook (2 polls; in PRE/POST also 3 minutes apart). It is counted on the move
against the corporate-action adjusted reference, so a configured split never confirms a fake
crash. A new reference (re-pin or new session day) restarts every count [O-39, O-59].

The Decider holds no alert state: which levels already fired, re-arming and budgets are the
gates' job (``scoring.gates``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from newsengine.config import Settings
from newsengine.market.calendar import MarketCalendar
from newsengine.models import (
    AlertKind,
    Confidence,
    Freshness,
    Story,
    StoryStatus,
    Tier,
)
from newsengine.prices.book import PriceState
from newsengine.scoring.candidates import (
    DIGEST_ROW_LEVEL,
    PRIORITY_P2,
    PRIORITY_P3,
    AlertCandidate,
    direction_of,
    level_int,
)
from newsengine.scoring.split_guard import SplitGuard

EXTENDED_CONFIRM_SPAN = timedelta(minutes=3)  # research 08 row 10, same as the PriceBook
STORY_ATTACH_WINDOW = timedelta(minutes=60)  # O-15: a story seen within 60 min is the cause


def effective_ladder(cfg: Settings) -> tuple[float, ...]:
    """``trigger_pct`` is the first rung; configured rungs above it follow."""
    t = cfg.price.trigger_pct
    return tuple(sorted({t} | {lvl for lvl in cfg.price.ladder if lvl > t}))


def rearm_below(cfg: Settings) -> float:
    """A ladder re-arms when abs(move_day) falls below this (3% by default) [O-13]."""
    return min(cfg.price.rearm_below_pct, cfg.price.trigger_pct)


@dataclass
class _Streak:
    count: int
    first_at: datetime
    sign: int


@dataclass
class _Track:
    key: tuple[date, float] | None = None  # (session_day, reference) the counts belong to
    last_obs: datetime | None = None
    streaks: dict[float, _Streak] = field(default_factory=dict)
    confirmed: set[float] = field(default_factory=set)


class Decider:
    def __init__(
        self,
        cfg: Settings,
        calendar: MarketCalendar,
        *,
        split_guard: SplitGuard | None = None,
    ) -> None:
        self.cfg = cfg
        self.calendar = calendar
        self.ladder = effective_ladder(cfg)
        self.digest_pct = min(cfg.price.digest_pct, self.ladder[0])
        self.confirm_polls = max(1, cfg.price.confirm_polls)
        self.ext_mult = cfg.price.extended_price_multiplier
        self.split = split_guard or SplitGuard(cfg)
        self._t: dict[str, _Track] = {}

    # ------------------------------------------------------------ helpers
    def _threshold(self, level: float, extended: bool) -> float:
        return level * (self.ext_mult if extended else 1.0)

    def _count(
        self, tr: _Track, move: float, obs: datetime, extended: bool, levels: Sequence[float]
    ) -> None:
        sign = 1 if move >= 0 else -1
        for level in levels:
            if abs(move) < self._threshold(level, extended):
                tr.streaks.pop(level, None)
                tr.confirmed.discard(level)
                continue
            s = tr.streaks.get(level)
            if s is None or s.sign != sign:
                s = _Streak(0, obs, sign)
                tr.confirmed.discard(level)
            s.count += 1
            tr.streaks[level] = s
            enough = s.count >= self.confirm_polls
            if enough and extended:
                enough = obs - s.first_at >= EXTENDED_CONFIRM_SPAN
            if enough:
                tr.confirmed.add(level)

    @staticmethod
    def attached_story(ticker: str, now: datetime, stories: Sequence[Story]) -> Story | None:
        """The most recently active open story for ``ticker`` seen within the last 60 min."""
        live = [
            s
            for s in stories
            if s.ticker.upper() == ticker.upper()
            and s.status is StoryStatus.OPEN
            and now - STORY_ATTACH_WINDOW <= s.last_seen <= now + timedelta(minutes=5)
        ]
        return max(live, key=lambda s: s.last_seen) if live else None

    # ------------------------------------------------------------ evaluate
    def evaluate(
        self,
        ticker: str,
        now: datetime,
        price_state: PriceState,
        stories: Sequence[Story] = (),
    ) -> list[AlertCandidate]:
        ps = price_state
        if ps.price is None or ps.ref_price is None or ps.observed_at is None:
            return []
        if ps.freshness is Freshness.DEAD:
            return []
        ticker = ticker.upper()
        ref = self.split.adjusted_ref(ticker, ps.session_day, ps.ref_price)
        move = (ps.price - ref) / ref * 100.0
        tr = self._t.setdefault(ticker, _Track())
        key = (ps.session_day, ref)
        if tr.key != key:  # new day or re-pinned reference: every count restarts
            tr.key = key
            tr.last_obs = None
            tr.streaks.clear()
            tr.confirmed.clear()
        levels = (self.digest_pct, *self.ladder)
        if tr.last_obs is None or ps.observed_at > tr.last_obs:
            tr.last_obs = ps.observed_at
            self._count(tr, move, ps.observed_at, ps.extended, levels)

        hit = [
            lvl
            for lvl in self.ladder
            if lvl in tr.confirmed and abs(move) >= self._threshold(lvl, ps.extended)
        ]
        story = self.attached_story(ticker, now, stories)
        low = ps.extended or ps.confidence is Confidence.LOW
        base = dict(
            ticker=ticker,
            session_day=ps.session_day,
            move_day=move,
            ref_price=ref,
            ref_time=ps.ref_time,
            reference_type=ps.reference_type,
            move_since_news=None,
            news_ref_price=None,
            news_ref_time=None,
            confidence=Confidence.LOW if low else Confidence.HIGH,
            score=None,
            origin="ladder",
            price=ps.price,
            session=ps.session,
            extended=ps.extended,
            direction=direction_of(move),
            observed_at=ps.observed_at,
            ref_provisional=ps.ref_provisional,
            tickers=(ticker,),
        )
        if hit:
            level = max(hit)
            trace = (f"decide:ladder {level:g}% move {move:+.2f}%",)
            if story is not None:
                return [
                    AlertCandidate(
                        tier=Tier.INTERRUPT,
                        priority=PRIORITY_P2,
                        kind=AlertKind.NEWS_AND_MOVE,
                        story_id=story.id,
                        ladder_level=level_int(level),
                        corroboration=story.corroboration,
                        needs_summary=True,
                        event_type=story.event_type.value,
                        trace=(*trace, f"decide:story {story.id}"),
                        **base,  # type: ignore[arg-type]
                    )
                ]
            return [
                AlertCandidate(
                    tier=Tier.INTERRUPT,
                    priority=PRIORITY_P2,
                    kind=AlertKind.PRICE_ONLY,
                    story_id=None,
                    ladder_level=level_int(level),
                    corroboration=None,
                    needs_summary=False,  # O-15: template reason, no Claude call
                    trace=trace,
                    **base,  # type: ignore[arg-type]
                )
            ]
        if self.digest_pct in tr.confirmed and abs(move) >= self._threshold(
            self.digest_pct, ps.extended
        ):
            return [
                AlertCandidate(
                    tier=Tier.DIGEST,
                    priority=PRIORITY_P3,
                    kind=AlertKind.PRICE_ONLY,
                    story_id=None,
                    ladder_level=DIGEST_ROW_LEVEL,
                    corroboration=None,
                    needs_summary=False,
                    trace=(f"decide:digest row {self.digest_pct:g}% move {move:+.2f}%",),
                    **base,  # type: ignore[arg-type]
                )
            ]
        return []
