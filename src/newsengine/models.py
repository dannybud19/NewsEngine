"""Domain models shared by every layer (ARCH 4.3) [O-12, O-24, O-32].

Rules:
- Every datetime is timezone-aware and stored as UTC. Naive datetimes are rejected, never
  guessed (ruff DTZ bans creating them in code too).
- Value objects (quotes, ticks, bars, latest prices, raw news items, bus events) are frozen.
  Aggregates that the pipeline grows over time (Article, Story, Alert, Digest) are mutable with
  assignment validation.
- Models never read the clock: every timestamp is passed in.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from newsengine.taxonomy import EventType, SourceKind


def _to_utc(v: datetime) -> datetime:
    if v.tzinfo is None or v.utcoffset() is None:
        raise ValueError("naive datetime rejected: every timestamp must be timezone-aware")
    return v.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_to_utc)]
Price = Annotated[float, Field(gt=0)]


def sha1_hex(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def url_key_for(canonical_url: str) -> str:
    """``url_key = sha1(canonical_url)`` (ARCH 9.1). Also the Article ``id``."""
    return sha1_hex(canonical_url)


NEW_YORK = ZoneInfo("America/New_York")


def ny_date(t: datetime) -> date:
    """Calendar date in New York (the market's day), not the UTC date."""
    return t.astimezone(NEW_YORK).date()


def provider_key(provider: str, provider_id: str) -> str:
    """Namespaced provider id, e.g. ``finnhub:123``, so two providers' ids never collide."""
    if not provider or ":" in provider:
        raise ValueError(f"bad provider name {provider!r}")
    return f"{provider}:{provider_id}"


def check_provider_key(v: str) -> str:
    provider, sep, rest = v.partition(":")
    if not sep or not provider or not rest:
        raise ValueError(f"provider id {v!r} must be namespaced as 'provider:id'")
    return v


ProviderKey = Annotated[str, AfterValidator(check_provider_key)]


def title_key_for(outlet_id: str, title_norm: str, day: date) -> str:
    """``title_key = sha1(outlet_id | title_norm | date)`` (ARCH 9.1)."""
    return sha1_hex(f"{outlet_id}|{title_norm}|{day.isoformat()}")


# ------------------------------------------------------------------ enums


class Session(StrEnum):
    PRE = "pre"
    REGULAR = "regular"
    POST = "post"
    CLOSED = "closed"


class Freshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    DEAD = "dead"


class Tier(StrEnum):
    """How loudly an item is delivered (not to be confused with retention tiers T0..T5)."""

    INTERRUPT = "interrupt"
    DIGEST_PRIORITY = "digest_priority"
    DIGEST = "digest"
    AMBIENT = "ambient"


class AlertKind(StrEnum):
    PRICE_ONLY = "price_only"
    NEWS_AND_MOVE = "news_and_move"
    EARLY_MOVE = "early_move"
    CRITICAL_NEWS = "critical_news"
    MARKET_WIDE = "market_wide"


class ReferenceType(StrEnum):
    """What a % move is measured against [O-24, O-76]. Pre-market and the regular session use
    the previous regular close; after today's regular close (POST) moves are measured from
    today's regular close."""

    PREV_REGULAR_CLOSE = "prev_regular_close"
    SESSION_CLOSE = "session_close"


class Confidence(StrEnum):
    HIGH = "high"
    LOW = "low"


class Corroboration(StrEnum):
    """How well a story is confirmed (research 08 row 18) [consultant P1-D].

    CONFIRMED:     a primary source (8-K, company IR, PR wire) or 2+ tier-1 newsrooms
    MULTI_SOURCE:  2+ independent outlets, no primary source
    SINGLE_SOURCE: one outlet only; the composer labels it "unconfirmed"
    """

    CONFIRMED = "confirmed"
    MULTI_SOURCE = "multi_source"
    SINGLE_SOURCE = "single_source"


class Cause(StrEnum):
    """How sure the engine is that the attached story explains the move [O-80].

    LIKELY:   a named event type about this company, confirmed
    POSSIBLE: the same, not confirmed; shown with its outlet count
    NONE:     judged, and nothing that may be named as the cause
    """

    LIKELY = "likely"
    POSSIBLE = "possible"
    NONE = "none"


class Direction(StrEnum):
    UP = "up"
    DOWN = "down"


class BarRes(StrEnum):
    M1 = "1m"
    M5 = "5m"
    H1 = "1h"
    D1 = "1d"


class ReasonStatus(StrEnum):
    """Where an alert's reason text came from (research 07)."""

    PENDING = "pending"
    SUMMARISED = "summarised"
    NO_CATALYST = "no_catalyst"
    UNSUMMARISED = "unsummarised"  # fallback headline or template


class StoryStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class DigestReason(StrEnum):
    WORK_START = "work_start"
    WAKE = "wake"
    RESTART = "restart"
    RECONNECT = "reconnect"  # after a network outage longer than 5 min (P8a)
    ON_DEMAND = "on_demand"  # GET /digest?since= preview, never delivered (P8a)


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


# ------------------------------------------------------------------ base classes


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Mutable(BaseModel):
    model_config = ConfigDict(validate_assignment=True, extra="forbid")


class SourceRef(_Frozen):
    """A link kept forever at every retention tier [D-12]."""

    url: str
    headline: str
    outlet: str | None = None


class PricePoint(_Frozen):
    t: UtcDatetime
    p: Price


# ------------------------------------------------------------------ prices


class PriceQuote(_Frozen):
    """One provider answer for one ticker."""

    ticker: str
    price: Price
    prev_close: Price | None = None
    # NY trading date of ``prev_close``, only when the provider dates it (Alpaca
    # ``prevDailyBar.t``); undated closes are a cross-check, never the reference [O-39]
    prev_close_date: date | None = None
    # the newest regular close the provider knows, with its NY trading date: before the open
    # and at the weekend this is the reference, and ``prev_close`` is the one before it
    day_close: Price | None = None
    day_close_date: date | None = None
    observed_at: UtcDatetime  # provider timestamp of the trade/quote
    fetched_at: UtcDatetime  # our clock
    source: str
    session: Session
    is_extended: bool = False
    is_backfill: bool = False


class PriceTick(_Frozen):
    ts: UtcDatetime
    symbol: str
    source: str
    price: Price
    volume: float | None = None
    session: Session


class PriceBar(_Frozen):
    symbol: str
    res: BarRes
    t: UtcDatetime
    o: Price
    h: Price
    l: Price  # noqa: E741  (OHLC naming)
    c: Price
    v: float = 0.0
    n: int = 0
    session: Session | None = None
    expire_at: UtcDatetime | None = None  # None = keep forever (1d bars)

    @property
    def bar_id(self) -> str:
        """Deterministic ``_id`` so every rollup is an idempotent upsert (research 05 2.2)."""
        return f"{self.symbol}|{self.res.value}|{self.t.isoformat().replace('+00:00', 'Z')}"


class LatestPrice(_Frozen):
    symbol: str
    price: Price
    as_of: UtcDatetime
    source: str
    prev_close: Price | None = None  # the pinned session reference close (ref_price) [O-39]
    prev_close_time: UtcDatetime | None = None  # ref_time
    ref_source: str | None = None  # provider name, or "own" for our own last regular tick
    ref_provisional: bool = False  # undated close used until a dated one arrives [O-39]
    move_day_pct: float | None = None
    session: Session
    extended: bool = False  # PRE/POST label [D-16]
    stale: bool = False
    freshness: Freshness = Freshness.FRESH
    age_s: float = 0.0
    confidence: Confidence = Confidence.HIGH


# ------------------------------------------------------------------ news


class NewsItem(_Frozen):
    """What a news provider adapter returns, before normalisation."""

    provider: str
    provider_id: str | None = None
    url: str
    headline: str
    snippet: str | None = None
    outlet_label: str | None = None
    published_at: UtcDatetime
    first_seen_at: UtcDatetime
    tickers: tuple[str, ...] = ()
    source_kind: SourceKind = SourceKind.NEWS
    extra: dict[str, Any] = Field(default_factory=dict)


class ArticleVersion(_Frozen):
    title: str
    seen_at: UtcDatetime
    content_hash: str | None = None


class Article(_Mutable):
    """A stored, normalised article. ``id`` is the url_key; headline, URL and one-liner are kept
    forever at every retention tier [D-12]. No full article text is ever stored [O-32]."""

    id: str
    canonical_url: str
    provider_ids: list[ProviderKey] = Field(default_factory=list)  # "finnhub:123"
    outlet_id: str
    source_kind: SourceKind = SourceKind.NEWS
    title: str
    title_norm: str
    flags: list[str] = Field(default_factory=list)
    snippet: str | None = None
    one_line: str
    published_at: UtcDatetime
    seen_at: UtcDatetime
    tickers: list[str] = Field(default_factory=list)
    relevance: dict[str, float] = Field(default_factory=dict)
    event_type: EventType | None = None
    type_confidence: float | None = Field(default=None, ge=0, le=1)
    story_ids: dict[str, str] = Field(default_factory=dict)
    syndicated_of: str | None = None
    content_hash: str | None = None
    versions: list[ArticleVersion] = Field(default_factory=list)
    embedding: list[float] | None = None
    embedder: str | None = None
    raw: dict[str, Any] | None = None
    tier: int = 0  # retention tier T0..T5

    @model_validator(mode="before")
    @classmethod
    def _default_id(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("id") and data.get("canonical_url"):
            data = {**data, "id": url_key_for(str(data["canonical_url"]))}
        return data

    @property
    def url_key(self) -> str:
        return url_key_for(self.canonical_url)

    @property
    def title_key(self) -> str:
        """Uses the New York calendar date, so a 19:30 ET headline keeps its own day."""
        return title_key_for(self.outlet_id, self.title_norm, ny_date(self.published_at))

    @property
    def url(self) -> str:
        return self.canonical_url

    @property
    def headline(self) -> str:
        return self.title


class Story(_Mutable):
    """Clustered news about one event for one ticker (research 04 calls this an "event")."""

    id: str
    ticker: str
    event_type: EventType
    status: StoryStatus = StoryStatus.OPEN
    first_seen: UtcDatetime
    # last price at or before ``first_seen``: the base of ``move_since_news`` and the 1.5%
    # early bar [O-35, O-62]. Filled from ``PriceBook.price_at`` (scoring.score helper)
    first_seen_price: Price | None = None
    last_seen: UtcDatetime
    seed_article_id: str
    headline_article_id: str
    headline: str
    one_line: str
    article_ids: list[str] = Field(default_factory=list)
    sources: list[SourceRef] = Field(default_factory=list)
    centroid: list[float] | None = None
    outlets: list[str] = Field(default_factory=list)
    weighted_outlets_30m: float = 0.0
    tier1_outlets_30m: int = 0
    has_primary_source: bool = False
    corroboration: Corroboration = Corroboration.SINGLE_SOURCE
    novelty: float = Field(default=1.0, ge=0, le=1)
    # classifier confidence for the story's event type (best member of that type); the
    # scorer floors it at 0.95 when a primary source is present (research 03 s5.1)
    confidence: float | None = Field(default=None, ge=0, le=1)
    corrected: bool = False
    # "denial" (somebody says it is not so), "about_other" (another company's event), "unsure":
    # the event type stays, the story may be digested but never interrupts [O-83]
    flags: list[str] = Field(default_factory=list)
    follows: str | None = None
    alerted_tier: Tier | None = None
    price_path: list[PricePoint] = Field(default_factory=list)
    summary: str | None = None
    summary_status: ReasonStatus = ReasonStatus.PENDING
    tier: int = 0  # retention tier T0..T5


class Alert(_Mutable):
    """One alert, or one digest entry: DIGEST and DIGEST_PRIORITY candidates are stored as Alert
    rows with that ``tier`` too, so the digest is built from stored alerts [consultant P1-F].

    Numbers come from code; only ``reason`` may come from Claude [P4, O-02].

    Two reference prices [O-24, O-35]:
    - ``ref_price`` / ``reference_type`` / ``ref_time``: previous official regular-session close,
      required on every alert; ``move_pct`` is measured against it (ladder, market-wide).
      After today's regular close it is today's close instead (``reference_type`` =
      ``session_close``) and ``prev_close_price`` / ``move_prev_close_pct`` keep the day
      move [O-76].
    - ``news_ref_price`` / ``news_ref_time``: the price when the story was first seen;
      ``move_since_news_pct`` is measured against it (the 1.5% early bar). Optional, because a
      price-only alert has no story.
    """

    id: str
    seq: int | None = None
    tier: Tier
    kind: AlertKind
    priority: int = 0
    tickers: list[str] = Field(min_length=1)
    story_id: str | None = None
    session_day: date  # trading day the reference close belongs to (NY calendar)
    # previous-close reference [O-24]
    move_pct: float | None = None
    ref_price: Price
    reference_type: ReferenceType
    ref_time: UtcDatetime | None = None
    # the previous regular close and the move against it, kept on every alert so an
    # after-hours alert (measured from today's close) still shows the day move [O-76]
    prev_close_price: Price | None = None
    move_prev_close_pct: float | None = None
    # news-time reference [O-35]
    move_since_news_pct: float | None = None
    news_ref_price: Price | None = None
    news_ref_time: UtcDatetime | None = None
    price: Price | None = None
    session: Session
    extended: bool = False
    direction: Direction | None = None
    window_start: UtcDatetime | None = None  # market-wide grouping window [O-24]
    confidence: Confidence = Confidence.HIGH
    corroboration: Corroboration | None = None  # None for price-only alerts [P1-D]
    # None = never judged: a row stored before O-80. Show it like ``Cause.NONE``, and never
    # read it as "the engine looked and found nothing"
    cause: Cause | None = None
    # The price was dead when this was made [O-84]: ``price`` and ``move_pct`` keep the last
    # known numbers for the gates, and no reader may show them as the current move
    price_stale: bool = False
    reason: str
    reason_status: ReasonStatus = ReasonStatus.PENDING
    url: str | None = None
    sources: list[SourceRef] = Field(default_factory=list)
    score: float | None = None
    ladder_level: int | None = None
    arm: int = Field(default=0, ge=0)  # bumps each time the ladder re-arms below 3% [O-51]
    members: list[str] = Field(default_factory=list)  # market_wide: tickers in the group [O-24]
    deferred: bool = False
    hourly_cap_exempt: bool = False  # passed a spent budget as a >=7% step or critical [O-40]
    gate_trace: list[str] = Field(default_factory=list)
    delivered: dict[str, UtcDatetime] = Field(default_factory=dict)
    created_at: UtcDatetime
    updated_at: UtcDatetime
    is_backfill: bool = False
    tier_retention: int = 0  # retention tier T0..T5

    @model_validator(mode="after")
    def _check_refs(self) -> Alert:
        if (self.news_ref_price is None) != (self.news_ref_time is None):
            raise ValueError("news_ref_price and news_ref_time go together [O-35]")
        if self.kind is AlertKind.MARKET_WIDE and (
            self.direction is None or self.window_start is None
        ):
            raise ValueError("market_wide alerts need direction and window_start [O-24]")
        if self.kind is not AlertKind.MARKET_WIDE:
            if self.story_id is None and self.ladder_level is None:
                raise ValueError("an alert needs a story_id or a ladder_level for its dedupe key")
            if self.ladder_level is not None and self.direction is None:
                raise ValueError("ladder alerts need a direction for their dedupe key [O-51]")
        return self

    @property
    def unconfirmed(self) -> bool:
        return self.corroboration is Corroboration.SINGLE_SOURCE

    @property
    def dedupe_key(self) -> str:
        """Same key = same alert; ``Store.add_alert`` refuses a second one [consultant P1-B].

        - story alerts with no ladder level [O-52]: ``{kind}|{story_id}|{tier}``. No day: a
          story that runs from after-hours into the next pre-market is still one story. A
          DIGEST row can later be upgraded to an INTERRUPT row; the P6 gates decide whether
          that is allowed.
        - price ladder [O-51]: ``{kind}|{tickers}|ladder:{level}|{direction}|arm:{n}|{day}``,
          where ``arm`` counts re-arms (move fell back under 3%), so a second 4% move the same
          day after a re-arm is a new alert. Any alert with a ``ladder_level`` uses this
          family, a ``news_and_move`` ladder row with a story attached included (ARCH 4.3
          table), so a story that alerted at 4% can still push its 7% step.
        - market-wide:   ``market_wide|mw|{direction}|{window_start}|{session_day}``

        Gate state (one-per-story, ladder steps, budgets) is rebuilt at start-up from
        ``Store.alerts_on(session_day)``, not only from the snapshot, so a crash between
        publish and snapshot cannot re-alert.
        """
        day = self.session_day.isoformat()
        if self.kind is AlertKind.MARKET_WIDE:
            assert self.direction is not None and self.window_start is not None
            start = self.window_start.strftime("%Y-%m-%dT%H:%MZ")
            return f"market_wide|mw|{self.direction.value}|{start}|{day}"
        if self.story_id is not None and self.ladder_level is None:
            return f"{self.kind.value}|{self.story_id}|{self.tier.value}"
        assert self.direction is not None
        tickers = "+".join(sorted(t.upper() for t in self.tickers))
        return (
            f"{self.kind.value}|{tickers}|ladder:{self.ladder_level}|{self.direction.value}"
            f"|arm:{self.arm}|{day}"
        )


class DigestItem(_Frozen):
    ticker: str
    headline: str
    one_line: str
    url: str | None = None
    unconfirmed: bool = False  # single-source story, printed "unconfirmed" [O-38]
    score: float | None = None
    deferred: bool = False
    story_id: str | None = None
    alert_id: str | None = None
    event_type: EventType | None = None
    tier: Tier = Tier.DIGEST
    move_pct: float | None = None
    priority: int = 0
    # shown instead of ``move_pct`` when the day's move is not the number to lead with
    move_text: str | None = None
    # confirmed critical news that would have interrupted: the lid was shut, or work was over.
    # Tells it apart from minor news in a wake digest [O-14, D-10]
    critical: bool = False


class PairedDigestItem(DigestItem):
    """Rendered only. The first URL and move remain the primary ones."""

    urls: tuple[str, str]
    moves_pct: tuple[float | None, float | None]


class Digest(_Mutable):
    id: str
    created_at: UtcDatetime
    window_from: UtcDatetime
    window_to: UtcDatetime
    reason: DigestReason
    alert_ids: list[str] = Field(default_factory=list)
    items: list[DigestItem | PairedDigestItem] = Field(default_factory=list)
    tickers: list[str] = Field(default_factory=list)
    expire_at: UtcDatetime | None = None  # 12 months (ARCH 14.4)


# ------------------------------------------------------------------ engine state


class IngestState(_Frozen):
    key: str  # e.g. "news:finnhub", "price:alpaca"
    last_success: UtcDatetime | None = None
    watermark: UtcDatetime | None = None
    cursor: str | None = None
    consecutive_failures: int = 0
    last_error: str | None = None


class BusEvent(_Frozen):
    seq: int = Field(ge=1)
    type: str
    ts: UtcDatetime
    payload: dict[str, Any] = Field(default_factory=dict)


class ProviderStatus(_Frozen):
    name: str
    kind: str  # "price" | "news" | "enricher"
    breaker: BreakerState = BreakerState.CLOSED
    active: bool = False
    last_ok: UtcDatetime | None = None
    consecutive_failures: int = 0
    quota_used: int | None = None
    quota_left: int | None = None
    sticky_until: UtcDatetime | None = None
    last_error: str | None = None  # why it last failed, for /health; never a key or a URL
