"""Helpers for the P6a gate tests: scripted price paths through a real PriceBook, the Decider
and the AlertGates, all on fake time (BUILD_PLAN P6a).

``Rig.poll(t, {"NVDA": 4.3})`` feeds one quote per ticker (the % move vs a pinned, dated
previous close of 100), observes every ticker in the gates, evaluates the Decider and applies
each candidate. Results are kept on the rig so a test can count pushes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from newsengine.clock import FakeClock
from newsengine.config import Settings
from newsengine.market.calendar import StaticCalendar
from newsengine.market.quiet import QuietHours
from newsengine.models import (
    AlertKind,
    Confidence,
    Corroboration,
    Direction,
    ReferenceType,
    Session,
    Story,
    Tier,
    ny_date,
)
from newsengine.prices.book import PriceBook, PriceState
from newsengine.scoring.candidates import AlertCandidate, Origin
from newsengine.scoring.decide import Decider
from newsengine.scoring.gates import AlertGates, GateResult
from newsengine.taxonomy import EventType
from tests.fakes.prices import et, quote

LONDON = ZoneInfo("Europe/London")
CAL = StaticCalendar()
REF = 100.0
DAY = date(2026, 12, 17)  # a Thursday; London = UTC in December, New York = UTC-5
TICKERS = ("NVDA", "AAPL", "MSFT", "GOOGL", "AMZN")


def uk(y: int, m: int, d: int, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    """A London wall time as aware UTC."""
    return datetime(y, m, d, hh, mm, ss, tzinfo=LONDON).astimezone(UTC)


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def fake_story_ref(
    ticker: str = "NVDA",
    story_id: str = "s1",
    first_seen: datetime | None = None,
    *,
    last_seen: datetime | None = None,
    event_type: EventType = EventType.OTHER,
    corroboration: Corroboration = Corroboration.SINGLE_SOURCE,
) -> Story:
    first = first_seen or et(2026, 12, 17, 10, 0)
    return Story(
        id=story_id,
        ticker=ticker,
        event_type=event_type,
        first_seen=first,
        last_seen=last_seen or first,
        seed_article_id="a1",
        headline_article_id="a1",
        headline=f"{ticker} headline",
        one_line=f"{ticker} one line",
        corroboration=corroboration,
    )


def cand(
    ticker: str = "NVDA",
    *,
    at: datetime | None = None,
    move: float = 4.2,
    tier: Tier = Tier.INTERRUPT,
    kind: AlertKind = AlertKind.PRICE_ONLY,
    origin: Origin = "ladder",
    level: int | None = 4,
    story_id: str | None = None,
    priority: int = 2,
    corroboration: Corroboration | None = None,
    event_type: str | None = None,
    session: Session = Session.REGULAR,
    **extra: Any,
) -> AlertCandidate:
    """A hand-made candidate for gate tests that do not need a price path."""
    t = at or et(2026, 12, 17, 10, 0)
    return AlertCandidate(
        tier=tier,
        priority=priority,
        kind=kind,
        ticker=ticker,
        story_id=story_id,
        session_day=CAL.session_day(t),
        move_day=move,
        ref_price=REF,
        ref_time=CAL.previous_regular_close(t),
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        move_since_news=None,
        news_ref_price=None,
        news_ref_time=None,
        ladder_level=level,
        confidence=Confidence.HIGH,
        corroboration=corroboration,
        needs_summary=story_id is not None,
        score=None,
        origin=origin,
        price=REF * (1 + move / 100),
        session=session,
        direction=Direction.UP if move >= 0 else Direction.DOWN,
        observed_at=t,
        event_type=event_type,
        tickers=(ticker,),
        **extra,
    )


@dataclass
class Rig:
    cfg: Settings
    clock: FakeClock
    book: PriceBook
    decider: Decider
    gates: AlertGates
    states: dict[str, PriceState] = field(default_factory=dict)
    results: list[tuple[str, datetime, GateResult]] = field(default_factory=list)
    ref: float = REF

    def poll(
        self,
        t: datetime,
        moves: Mapping[str, float | None],
        *,
        stories: Mapping[str, Sequence[Story]] | None = None,
        second_source: bool = False,
        ref: Mapping[str, float] | None = None,
    ) -> list[tuple[str, GateResult]]:
        stories = stories or {}
        for tk, m in moves.items():
            if m is None:
                continue
            base = (ref or {}).get(tk, self.ref)
            pc_date = ny_date(self.book.expected_close(CAL.session_day(t)))
            self.book.update(
                quote(round(base * (1 + m / 100), 6), t, pc=base, pc_date=pc_date, ticker=tk)
            )
        for tk in self.book.tickers:
            self.states[tk] = self.book.state(tk, t)
            self.gates.observe(tk, self.states[tk], t)
        out: list[tuple[str, GateResult]] = []
        for tk in moves:
            for c in self.decider.evaluate(tk, t, self.states[tk], stories.get(tk, [])):
                if second_source:
                    c = c.with_(second_source_confirms=True)
                r = self.gates.apply(c, t)
                out.append((tk, r))
                self.results.append((tk, t, r))
        return out

    # ---------------------------------------------------------- views
    def new(self) -> list[GateResult]:
        return [r for _, _, r in self.results if r.action == "new"]

    def pushes(self) -> list[GateResult]:
        """New alerts that interrupt (what reaches Danny's screen)."""
        return [r for r in self.new() if r.alert is not None and r.alert.tier is Tier.INTERRUPT]

    def actions(self) -> list[str]:
        return [r.action for _, _, r in self.results]


def make_rig(cfg: Settings | None = None, *, start: datetime | None = None) -> Rig:
    cfg = cfg or settings()
    clock = FakeClock(start or et(2026, 12, 17, 9, 30))
    book = PriceBook(CAL, cfg, clock=clock)
    rig_states: dict[str, PriceState] = {}
    gates = AlertGates(cfg, QuietHours(cfg.quiet_hours), CAL, clock, peers=lambda: dict(rig_states))
    rig = Rig(cfg, clock, book, Decider(cfg, CAL), gates, states=rig_states)
    return rig


def price_path(
    rig: Rig,
    ticker: str,
    start: datetime,
    moves: Iterable[float | None],
    *,
    step_s: float = 60,
    **kw: Any,
) -> list[GateResult]:
    out: list[GateResult] = []
    for i, m in enumerate(moves):
        t = start + timedelta(seconds=step_s * i)
        out.extend(r for _, r in rig.poll(t, {ticker: m}, **kw))
    return out


def run_scenario(
    paths: Mapping[str, Sequence[float | None]],
    start: datetime,
    *,
    step_s: float = 60,
    cfg: Settings | None = None,
    rig: Rig | None = None,
    **kw: Any,
) -> Rig:
    """Poll every ticker's path in lock step, one poll per ``step_s``."""
    rig = rig or make_rig(cfg, start=start)
    n = max(len(p) for p in paths.values())
    for i in range(n):
        t = start + timedelta(seconds=step_s * i)
        moves = {tk: (p[i] if i < len(p) else p[-1]) for tk, p in paths.items()}
        rig.poll(t, moves, **kw)
    return rig


def price_state(
    ticker: str,
    move: float | None,
    t: datetime,
    *,
    ref: float = REF,
    session: Session | None = None,
) -> PriceState:
    """A hand-made PriceState (for ``AlertGates.observe`` and peers in direct gate tests)."""
    from newsengine.models import Freshness

    s = session or CAL.session_at(t)
    return PriceState(
        ticker=ticker,
        price=None if move is None else ref * (1 + move / 100),
        observed_at=t,
        provider="finnhub",
        ref_price=ref,
        ref_time=CAL.previous_regular_close(t),
        ref_source="alpaca",
        ref_provisional=False,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        move_day=move,
        high_water=move or 0.0,
        confirmed_levels=(),
        session=s,
        session_day=CAL.session_day(t),
        extended=s in (Session.PRE, Session.POST),
        confidence=Confidence.HIGH,
        freshness=Freshness.FRESH,
        age_s=0.0,
        disagreement=False,
        ref_mismatch=False,
    )


def bare_gates(
    cfg: Settings | None = None, peers: dict[str, PriceState] | None = None
) -> AlertGates:
    cfg = cfg or settings()
    peer_states = peers if peers is not None else {}
    return AlertGates(
        cfg,
        QuietHours(cfg.quiet_hours),
        CAL,
        FakeClock(et(2026, 12, 17, 9, 30)),
        peers=lambda: dict(peer_states),
    )


def push(
    gates: AlertGates, ticker: str, t: datetime, move: float = 4.2, level: int = 4, **kw: Any
) -> GateResult:
    """A price-only ladder candidate through its confirm-poll hold: apply at ``t`` (hold) and
    one minute later (decides)."""
    first = gates.apply(cand(ticker, at=t, move=move, level=level, **kw), t)
    if first.action != "hold":
        return first
    t2 = t + timedelta(minutes=1)
    return gates.apply(cand(ticker, at=t2, move=move, level=level, **kw), t2)
