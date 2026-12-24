"""Decider: the decision table, price rows (P6a) and news rows (P6b) (ARCH 10.2, research 03 s5.3).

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
crash. A new reference (re-pin, new session day, or today's close after the bell) restarts every
count [O-39, O-59, O-76]. After today's regular close the ladder measures from that close, so
an after-hours earnings drop climbs its own ladder [O-76].

A DEAD price stops all price rows and the early bar, but not the news rows: they carry
``price_stale`` and show no percentage [O-84]. A price without a reference close is treated the
same way: on a new day, before the first quote, there is no move to measure, and a story that
waited for one could be closed (24 h after its last article) before anybody heard of it.

News rows (P6b) [D-07, D-08, O-13, O-14, O-16, O-33, O-35, O-38]. For every open story of
the ticker the news score N is computed (``scoring.score``) and the best row is proposed:

- P1 heavy story and abs(``move_since_news``) >= ``early_bar_pct`` (1.5%) confirmed inside the
  ``move_since_news_window_min`` (60 min) after ``first_seen`` -> INTERRUPT ``early_move``
  when abs(move_day) < trigger, else ``news_and_move``. ``move_since_news`` is measured from
  ``story.first_seen_price`` (the price when the story was first seen) [O-35], so a move that
  happened before the news never counts. Confirmation uses the ladder rule (2 polls; PRE/POST
  also 3 minutes apart) on the current value: nothing is latched.
- P2 critical story and ``critical_news_interrupts`` -> INTERRUPT ``critical_news`` ("price not
  moved yet") [O-14, O-33].
- P3 heavy story without the early move, N >= ``digest_news`` (30), a critical story while
  ``critical_news_interrupts`` is off, or any EARNINGS story -> DIGEST (stored as an Alert
  row) [O-16, O-38].
- P4 anything else -> no candidate (AMBIENT: the story stays visible in ``/stories``).

Story candidates have ``origin="news"`` (dedupe key ``{kind}|{story_id}|{tier}``, O-52) and
carry ``score`` (N), ``corroboration`` (single source = "unconfirmed", O-38) and the news
reference: ``news_ref_price = story.first_seen_price``, ``news_ref_time = story.first_seen``,
``move_since_news`` (the current value at decision time). The
ladder row's attached story carries the same news fields. Ladder candidates come first in the
returned list, then news candidates by priority.

The Decider holds no alert state: which levels already fired, re-arming and budgets are the
gates' job (``scoring.gates``). Its only memory is the confirmation counts (ladder levels and,
per story, the early bar).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta

from newsengine.config import Settings
from newsengine.market.calendar import MarketCalendar
from newsengine.models import (
    AlertKind,
    Cause,
    Confidence,
    Freshness,
    ReferenceType,
    Story,
    StoryStatus,
    Tier,
)
from newsengine.prices.book import PriceState
from newsengine.scoring.candidates import (
    DIGEST_ROW_LEVEL,
    PRIORITY_P1,
    PRIORITY_P2,
    PRIORITY_P3,
    AlertCandidate,
    direction_of,
    level_int,
)
from newsengine.scoring.cause import better, cause_order, grade
from newsengine.scoring.score import NewsVerdict, judge, move_since_news
from newsengine.scoring.split_guard import SplitGuard
from newsengine.taxonomy import EventType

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
class _Early:
    """Early-bar confirmation for one story [O-35]."""

    count: int = 0
    first_at: datetime | None = None
    sign: int = 0
    confirmed: bool = False
    last_obs: datetime | None = None
    base: float | None = None  # first_seen_price the counts belong to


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
        self.early_bar = cfg.price.early_bar_pct
        self.early_window = timedelta(minutes=cfg.price.move_since_news_window_min)
        self._t: dict[str, _Track] = {}
        self._early: dict[str, _Early] = {}

    # ------------------------------------------------------------ helpers
    def _ref(self, ticker: str, ps: PriceState) -> float:
        """The reference the ladder measures from. A corporate action adjusts only the
        previous close: today's close (after hours, O-76) is already post-action."""
        assert ps.ref_price is not None
        if ps.reference_type is ReferenceType.SESSION_CLOSE:
            return ps.ref_price
        return self.split.adjusted_ref(ticker, ps.session_day, ps.ref_price)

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
    def attached_story(
        ticker: str,
        now: datetime,
        stories: Sequence[Story],
        *,
        heavy_since: datetime | None = None,
        verdicts: dict[str, NewsVerdict] | None = None,
        not_cause: Collection[str] = (),
    ) -> Story | None:
        """The story a ladder move is attached to [O-15]: of the open stories for ``ticker``
        seen within the last 60 min the best possible cause, by grade, then type severity,
        then newest [O-81]. When none of them can be the cause, or the best one is less sure
        than it (P6b): the highest-scoring heavy story first seen since ``heavy_since`` (the
        reference close), so an overnight earnings story stays the cause of the pre-market
        move it explains."""
        live = [
            s
            for s in stories
            if s.ticker.upper() == ticker.upper()
            and s.status is StoryStatus.OPEN
            and now - STORY_ATTACH_WINDOW <= s.last_seen <= now + timedelta(minutes=5)
        ]
        best = max(live, key=lambda s: cause_order(s, rejected=s.id in not_cause), default=None)
        sure = Cause.NONE if best is None or best.id in not_cause else grade(best)
        if heavy_since is None or not verdicts:
            return best
        heavy = [
            s
            for s in stories
            if s.ticker.upper() == ticker.upper()
            and s.id in verdicts
            and s.id not in not_cause
            and verdicts[s.id].heavy
            and heavy_since <= s.first_seen <= now
        ]
        if not heavy:
            return best
        top = max(heavy, key=lambda s: (better(grade(s), sure), verdicts[s.id].n, s.first_seen))
        # a "possible" story of this hour never beats a confirmed one from last night [O-81]
        return top if best is None or sure is Cause.NONE or better(grade(top), sure) else best

    # ------------------------------------------------------------ evaluate
    def evaluate(
        self,
        ticker: str,
        now: datetime,
        price_state: PriceState,
        stories: Sequence[Story] = (),
        *,
        not_cause: Collection[str] = (),
    ) -> list[AlertCandidate]:
        """``not_cause``: ids of stories Claude already rejected as the cause of a move."""
        ps = price_state
        if ps.price is None or ps.observed_at is None:
            return []
        if ps.ref_price is None:  # no close to measure from yet: no move, so a dead price
            ps = replace(ps, ref_price=ps.price, ref_time=ps.observed_at, freshness=Freshness.DEAD)
        assert ps.price is not None and ps.observed_at is not None
        # A dead price (no extended-hours trades, a provider outage) never makes a price row or
        # an early move, but news does not wait for it [O-33, O-84].
        dead = ps.freshness is Freshness.DEAD
        ticker = ticker.upper()
        ref = self._ref(ticker, ps)
        move = (ps.price - ref) / ref * 100.0
        prev = (
            None
            if ps.prev_close_price is None
            else self.split.adjusted_ref(ticker, ps.session_day, ps.prev_close_price)
        )
        tr = self._t.setdefault(ticker, _Track())
        key = (ps.session_day, ref)
        if tr.key != key:  # new day or re-pinned reference: every count restarts
            tr.key = key
            tr.last_obs = None
            tr.streaks.clear()
            tr.confirmed.clear()
        levels = (self.digest_pct, *self.ladder)
        if not dead and (tr.last_obs is None or ps.observed_at > tr.last_obs):
            tr.last_obs = ps.observed_at
            self._count(tr, move, ps.observed_at, ps.extended, levels)

        hit = [
            lvl
            for lvl in self.ladder
            if not dead and lvl in tr.confirmed and abs(move) >= self._threshold(lvl, ps.extended)
        ]
        mine = [s for s in stories if s.ticker.upper() == ticker and s.status is StoryStatus.OPEN]
        verdicts = {s.id: judge(s, self.cfg, stories) for s in mine}
        story = self.attached_story(
            ticker,
            now,
            mine,
            heavy_since=ps.ref_time,
            verdicts=verdicts,
            not_cause=not_cause,
        )
        low = dead or ps.extended or ps.confidence is Confidence.LOW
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
            price_stale=dead,
            tickers=(ticker,),
            prev_close_price=prev,
            move_prev_close=None if prev is None else (ps.price - prev) / prev * 100.0,
        )
        out: list[AlertCandidate] = []
        if hit:
            level = max(hit)
            trace = (f"decide:ladder {level:g}% move {move:+.2f}%",)
            if story is not None:
                v = verdicts.get(story.id)
                news = self._news_fields(story, ps)
                out.append(
                    AlertCandidate(
                        tier=Tier.INTERRUPT,
                        priority=PRIORITY_P2,
                        kind=AlertKind.NEWS_AND_MOVE,
                        story_id=story.id,
                        ladder_level=level_int(level),
                        corroboration=story.corroboration,
                        needs_summary=True,
                        event_type=story.event_type.value,
                        cause=Cause.NONE if story.id in not_cause else grade(story),
                        trace=(*trace, f"decide:story {story.id}"),
                        **{**base, **news, "score": v.n if v else None},  # type: ignore[arg-type]
                    )
                )
            else:
                out.append(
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
                )
        elif (
            not dead
            and self.digest_pct in tr.confirmed
            and abs(move) >= self._threshold(self.digest_pct, ps.extended)
        ):
            out.append(
                AlertCandidate(
                    tier=Tier.DIGEST,
                    priority=PRIORITY_P3,
                    kind=AlertKind.PRICE_ONLY,
                    story_id=None,
                    ladder_level=DIGEST_ROW_LEVEL,
                    corroboration=None,
                    needs_summary=False,
                    cause_story_id=None if story is None else story.id,
                    trace=(f"decide:digest row {self.digest_pct:g}% move {move:+.2f}%",),
                    **base,  # type: ignore[arg-type]
                )
            )
        news_rows: list[AlertCandidate] = []
        for s in mine:
            c = self._news_row(s, verdicts[s.id], ps, move, base)
            if c is not None:
                news_rows.append(c)
        news_rows.sort(key=lambda c: (c.priority, -(c.score or 0.0), c.story_id or ""))
        return [*out, *news_rows]

    # ------------------------------------------------------------ news rows (P6b)
    def _news_fields(self, story: Story, ps: PriceState) -> dict[str, object]:
        """``move_since_news``, ``news_ref_price``, ``news_ref_time`` for a story [O-35]."""
        if story.first_seen_price is None:
            return {"move_since_news": None, "news_ref_price": None, "news_ref_time": None}
        # a dead price cannot have reacted to the news: no number rather than a false 0.0%
        msn = None if ps.freshness is Freshness.DEAD else move_since_news(story, ps.price)
        return {
            "move_since_news": msn,
            "news_ref_price": story.first_seen_price,
            "news_ref_time": story.first_seen,
        }

    def early_confirmed(self, story: Story, ps: PriceState) -> bool:
        """Count the early bar on ``move_since_news`` for ``story`` with this poll. True while
        the CURRENT move since news has held the bar for ``confirm_polls`` consecutive polls
        inside the window after ``first_seen`` [O-35, D-08]. Nothing is latched: a spike that
        reverted before the story turned heavy never interrupts later (PR #19 review)."""
        base = story.first_seen_price
        if base is None or ps.price is None or ps.observed_at is None:
            return False
        e = self._early.setdefault(story.id, _Early())
        if e.base != base:  # first_seen_price (re)set: start over
            self._early[story.id] = e = _Early(base=base)
        obs = ps.observed_at
        if e.last_obs is not None and obs <= e.last_obs:
            return e.confirmed
        e.last_obs = obs
        msn = (ps.price - base) / base * 100.0
        inside = story.first_seen <= obs <= story.first_seen + self.early_window
        if not inside or abs(msn) < self._threshold(self.early_bar, ps.extended):
            e.count, e.first_at, e.sign, e.confirmed = 0, None, 0, False
            return False
        sign = 1 if msn > 0 else -1
        if sign != e.sign or e.first_at is None:
            e.count, e.first_at, e.sign = 0, obs, sign
        e.count += 1
        enough = e.count >= self.confirm_polls
        if enough and ps.extended:
            enough = obs - e.first_at >= EXTENDED_CONFIRM_SPAN
        e.confirmed = enough
        return e.confirmed

    def _news_row(
        self,
        story: Story,
        v: NewsVerdict,
        ps: PriceState,
        move: float,
        base: dict[str, object],
    ) -> AlertCandidate | None:
        early = ps.freshness is not Freshness.DEAD and self.early_confirmed(story, ps) and v.heavy
        trigger = self._threshold(self.ladder[0], ps.extended)
        score_txt = f"decide:N {v.n:.1f} {story.event_type.value}"
        common: dict[str, object] = {
            **base,
            **self._news_fields(story, ps),
            "story_id": story.id,
            "ladder_level": None,
            "origin": "news",
            "score": v.n,
            "corroboration": story.corroboration,
            "event_type": story.event_type.value,
        }
        if early:
            kind = AlertKind.EARLY_MOVE if abs(move) < trigger else AlertKind.NEWS_AND_MOVE
            msn = common["move_since_news"]
            return AlertCandidate(
                tier=Tier.INTERRUPT,
                priority=PRIORITY_P1,
                kind=kind,
                needs_summary=True,
                trace=(score_txt, f"decide:P1 heavy + early move {msn:+.2f}% since news"),
                **common,  # type: ignore[arg-type]
            )
        if v.critical and self.cfg.alerts.critical_news_interrupts:
            return AlertCandidate(
                tier=Tier.INTERRUPT,
                priority=PRIORITY_P2,
                kind=AlertKind.CRITICAL_NEWS,
                needs_summary=True,
                trace=(score_txt, "decide:P2 confirmed critical news, price not moved yet"),
                **common,  # type: ignore[arg-type]
            )
        why = None
        if v.heavy:
            why = "heavy, no early move"
        elif v.critical:
            why = "critical (critical_news_interrupts off)"
        elif v.n >= self.cfg.scoring.digest_news:
            why = f"N >= {self.cfg.scoring.digest_news:g}"
        elif story.event_type is EventType.EARNINGS:
            why = "earnings always digested [O-16]"
        if why is None:
            return None  # P4 AMBIENT: no Alert row
        return AlertCandidate(
            tier=Tier.DIGEST,
            priority=PRIORITY_P3,
            kind=AlertKind.NEWS_AND_MOVE,
            needs_summary=False,
            trace=(score_txt, f"decide:P3 digest ({why})"),
            **common,  # type: ignore[arg-type]
        )
