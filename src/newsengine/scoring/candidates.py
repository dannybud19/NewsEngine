"""AlertCandidate: what the Decider proposes and the gates judge (BUILD_PLAN P6a, ARCH 10.2).

A candidate is not an alert yet. The gates (``scoring.gates``) decide whether it becomes a new
pushed alert, an update of an existing one, a hold, or nothing. Every number on it comes from
code (the price book or the story), never from Claude [O-02].

``origin`` picks the dedupe key family (ARCH 4.3, O-51, O-52):

- ``ladder``:      the P2 price row (``price_only``, or ``news_and_move`` with a story attached)
- ``news``:        the news rows (P1 ``early_move`` / ``news_and_move``, ``critical_news``,
                   story DIGEST rows), filled in by P6b
- ``market_wide``: a grouped alert built by the gates, never by the Decider
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Literal

from newsengine.models import (
    AlertKind,
    Cause,
    Confidence,
    Corroboration,
    Direction,
    ReferenceType,
    Session,
    Tier,
)

Origin = Literal["ladder", "news", "market_wide"]

# decision-table priorities (ARCH 10.2): lower number = more important
PRIORITY_P1 = 1
PRIORITY_P2 = 2
PRIORITY_P3 = 3
PRIORITY_P4 = 4
# ladder_level used by the 2.5% DIGEST row: it is below every ladder step
DIGEST_ROW_LEVEL = 0


@dataclass(frozen=True)
class AlertCandidate:
    tier: Tier
    priority: int
    kind: AlertKind
    ticker: str
    story_id: str | None
    session_day: date
    move_day: float | None
    ref_price: float
    ref_time: datetime | None
    reference_type: ReferenceType
    move_since_news: float | None
    news_ref_price: float | None
    news_ref_time: datetime | None
    ladder_level: int | None
    confidence: Confidence
    corroboration: Corroboration | None
    needs_summary: bool
    score: float | None
    origin: Origin
    # extras the gates and the composer read
    price: float | None = None
    session: Session = Session.REGULAR
    extended: bool = False
    direction: Direction | None = None
    observed_at: datetime | None = None  # provider time of the poll; one poll = one value
    ref_provisional: bool = False  # O-50: price-only alerts wait for a dated close
    cause: Cause | None = None  # price step with a story: how likely it is the cause [O-81]
    cause_story_id: str | None = None  # 2.5% digest row: names a story without owning it
    price_stale: bool = False  # the price is dead: a news row, no percentage shown [O-84]
    event_type: str | None = None  # story event type, for quiet_hours_breakthrough [O-01]
    second_source_confirms: bool = False  # split guard release [O-32]
    is_backfill: bool = False  # backfilled data never interrupts (ARCH 3.2 step 5)
    arm: int = 0  # set by the gates (O-51), the Decider leaves 0
    tickers: tuple[str, ...] = ()
    members: tuple[str, ...] = ()
    window_start: datetime | None = None
    top_move: float | None = None  # market_wide: largest member move, for the cap exemption
    # previous regular close and the move against it, whatever the reference [O-76]
    prev_close_price: float | None = None
    move_prev_close: float | None = None
    trace: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_critical_confirmed(self) -> bool:
        """Confirmed critical news: exempt from the hourly and daily cap [O-40, O-49]."""
        return (
            self.kind is AlertKind.CRITICAL_NEWS and self.corroboration is Corroboration.CONFIRMED
        )

    def with_(self, **changes: object) -> AlertCandidate:
        return replace(self, **changes)  # type: ignore[arg-type]


def direction_of(move: float | None) -> Direction | None:
    if move is None or move == 0:
        return None
    return Direction.UP if move > 0 else Direction.DOWN


def level_int(level: float) -> int:
    """Ladder levels are stored as whole percents on the alert (``ladder:4``)."""
    return round(level)
