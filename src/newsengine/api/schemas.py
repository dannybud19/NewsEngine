"""Response models for the REST API (ARCH 13) [D-02, D-04, O-32, O-38, O-39].

Every price-bearing view says how fresh it is: ``as_of`` (provider time of the last price),
``age_s``, ``stale`` and ``freshness``, plus the reference the move is measured against
(``ref_price``, ``ref_time``, ``ref_source``, ``ref_provisional``), so a stale number is
visible as stale and never silently passed off as live.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from newsengine.alerts.presentation import reason_parts
from newsengine.models import (
    Alert,
    Corroboration,
    Digest,
    Session,
    SourceRef,
    StoryStatus,
    Tier,
)
from newsengine.taxonomy import EventType


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TickerView(_Out):
    symbol: str
    company: str | None = None
    price: float | None = None
    as_of: datetime | None = None  # provider timestamp of the last price
    age_s: float | None = None
    stale: bool = True
    freshness: str = "none"  # fresh | stale | dead | none (never priced)
    provider: str | None = None
    session: Session
    session_label: str
    extended: bool = False
    move_day_pct: float | None = None
    ref_price: float | None = None  # pinned previous regular close [O-39]
    ref_time: datetime | None = None
    ref_source: str | None = None
    ref_provisional: bool = False
    confidence: str = "low"


class StoryView(_Out):
    id: str
    ticker: str
    event_type: EventType
    status: StoryStatus
    headline: str
    one_line: str
    url: str | None = None
    first_seen: datetime
    last_seen: datetime
    outlets: list[str] = Field(default_factory=list)
    corroboration: Corroboration
    unconfirmed: bool = False
    score: float | None = None  # news score N
    heavy: bool = False
    critical: bool = False
    alerted_tier: Tier | None = None
    first_seen_price: float | None = None
    article_count: int = 0
    sources: list[SourceRef] = Field(default_factory=list)  # every link kept for the story


class AlertView(Alert):
    """An alert as the API answers it: every stored field, plus the reason in two parts."""

    reason_text: str  # the headline or sentence without its grade
    outlet_count: int | None = None  # None: no story, or a move of several stocks

    @classmethod
    def of(cls, row: Alert) -> AlertView:
        text, outlets = reason_parts(row)
        return cls(**row.model_dump(), reason_text=text, outlet_count=outlets)


class TickerDetail(TickerView):
    why: str | None = None  # the latest why-line (alert reason or top story)
    why_source: str | None = None  # "alert" | "story" | None
    top_stories: list[StoryView] = Field(default_factory=list)
    last_alert: AlertView | None = None


class AlertPage(_Out):
    items: list[AlertView]
    count: int
    next_after_seq: int | None = None  # pass as ?after_seq= for the next page


class StoryPage(_Out):
    items: list[StoryView]
    count: int


class SessionPrice(_Out):
    t: datetime  # provider timestamp
    p: float
    s: Session


class PriceHistory(_Out):
    """``GET /tickers/{s}/prices``: the engine's own price line, oldest first."""

    symbol: str
    points: list[SessionPrice]
    truncated: bool = False  # older points in the asked range were left out


class HealthStatus(BaseModel):
    """``GET /health``: version, uptime, network gate, providers, per-ticker freshness,
    store mode, summariser spend, supervisor children, bus."""

    model_config = ConfigDict(extra="allow")

    version: str
    now: datetime
    next_session_change: datetime | None = None  # the next pre-market start, open, close or end
    degraded: bool
    network: dict[str, Any]
    providers: list[dict[str, Any]]
    tickers: list[dict[str, Any]]
    store: dict[str, Any]
    summariser: dict[str, Any]


class DigestView(Digest):
    """``GET /digest``: the digest plus, when it is empty, why (``note``)."""

    note: str | None = None
