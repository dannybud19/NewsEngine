"""The Store protocol: the one persistence contract (ARCH 14.1) [D-11, O-12, O-22, O-25].

Rules every implementation follows:
- Stores never read the clock. Every time-dependent call takes ``now`` or ``since``.
- They take and return models (copies: mutating a returned model never changes the store).
- ``compact()`` is generic: the caller says which fields to drop. The retention tier table
  lives above the store (``engine/retention.py``, P9) so ``store/`` imports only the foundation
  layer [consultant P1-E]. The one rule the store itself enforces is :data:`FOREVER_FIELDS`:
  URL, headline and one-line summary survive at every tier [D-12].
- DIGEST and DIGEST_PRIORITY candidates are stored as ``Alert`` rows with that tier, so the
  digest and ``/alerts?tier=`` read the same table [consultant P1-F].
- At start-up, alert gates are rebuilt from ``alerts_on(session_day)`` (today's stored alerts),
  not only from the snapshot [consultant P1-B].
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date, datetime
from typing import Final, Literal, Protocol, runtime_checkable

from newsengine.models import (
    Alert,
    Article,
    Digest,
    IngestState,
    LatestPrice,
    PriceBar,
    PriceTick,
    Story,
    Tier,
)

CompactKind = Literal["articles", "stories", "alerts"]

# Fields that may never be unset by compaction, per kind [D-12].
FOREVER_FIELDS: Final[dict[str, frozenset[str]]] = {
    "articles": frozenset({"id", "canonical_url", "title", "one_line", "published_at", "tickers"}),
    "stories": frozenset({"id", "ticker", "headline", "one_line", "sources", "first_seen"}),
    # alerts also keep every field their dedupe key or a paired validator depends on
    "alerts": frozenset(
        {
            "id",
            "url",
            "sources",
            "reason",
            "tickers",
            "created_at",
            "kind",
            "tier",
            "story_id",
            "session_day",
            "ladder_level",
            "arm",
            "direction",
            "window_start",
            "ref_price",
            "reference_type",
            "news_ref_price",
            "news_ref_time",
        }
    ),
}
# Which field holds the retention tier, and which timestamp ages the document.
TIER_FIELD: Final[dict[str, str]] = {
    "articles": "tier",
    "stories": "tier",
    "alerts": "tier_retention",
}
AGE_FIELD: Final[dict[str, str]] = {
    "articles": "published_at",
    "stories": "last_seen",
    "alerts": "created_at",
}
TICK_TTL_DAYS: Final[int] = 14  # raw ticks live 14 days (time series expireAfterSeconds)
COMPACT_MODELS: Final[dict[str, type[Article] | type[Story] | type[Alert]]] = {
    "articles": Article,
    "stories": Story,
    "alerts": Alert,
}


def check_compact(kind: str, unset_fields: Sequence[str], *, skip_alerted: bool = False) -> None:
    """The input rules every ``compact()`` enforces before touching a row (ValueError):
    a known kind, real optional fields only, and never a forever field [D-12]."""
    model = COMPACT_MODELS.get(kind)
    if model is None:
        raise ValueError(f"unknown kind {kind!r}; expected articles, stories or alerts")
    forbidden = FOREVER_FIELDS[kind].intersection(unset_fields)
    if forbidden:
        raise ValueError(f"{kind}: {sorted(forbidden)} are kept forever and cannot be unset")
    if skip_alerted and kind != "stories":
        raise ValueError("skip_alerted only applies to stories")
    for name in unset_fields:
        field = model.model_fields.get(name)
        if field is None:
            raise ValueError(f"{kind} has no field {name!r}")
        if field.is_required():
            raise ValueError(f"{kind}.{name} is required and cannot be unset")


class AlertKeyConflict(ValueError):
    """An alert update would take a live or retired key from a different row."""


@runtime_checkable
class Store(Protocol):
    # lifecycle
    async def init(self) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> bool: ...

    # prices
    async def add_ticks(self, ticks: Sequence[PriceTick]) -> None: ...
    async def ticks(self, symbol: str, start: datetime, end: datetime) -> list[PriceTick]: ...
    async def upsert_bars(self, bars: Sequence[PriceBar]) -> None: ...
    async def bars(
        self, symbol: str, res: str, start: datetime, end: datetime
    ) -> list[PriceBar]: ...
    async def set_latest(self, p: LatestPrice) -> None: ...
    async def latest(self, symbol: str) -> LatestPrice | None: ...
    async def all_latest(self) -> list[LatestPrice]: ...

    # news
    async def find_exact(
        self, provider_id: str | None, url_key: str, title_key: str
    ) -> Article | None: ...
    async def upsert_article(self, a: Article) -> bool: ...  # True if new
    async def recent_articles(self, ticker: str, since: datetime) -> list[Article]: ...
    async def similar(
        self, ticker: str, vector: Sequence[float], since: datetime, k: int = 10
    ) -> list[tuple[Article, float]]: ...  # O-22
    async def upsert_story(self, s: Story) -> None: ...
    async def get_story(self, story_id: str) -> Story | None: ...
    async def active_stories(self, ticker: str, since: datetime) -> list[Story]: ...
    async def stories(
        self, since: datetime, ticker: str | None = None, limit: int = 100
    ) -> list[Story]: ...

    # alerts and digests
    async def add_alert(self, a: Alert) -> bool: ...  # False if dedupe key (or id) exists
    # put back a row that already exists (start-up, read-back); never for a fresh alert
    async def restore_alert(self, a: Alert) -> bool: ...
    async def update_alert(self, a: Alert) -> None: ...  # merges ``delivered``, never clears
    async def alerts(
        self,
        since: datetime | None = None,
        symbol: str | None = None,
        after_seq: int | None = None,
        limit: int = 100,
        tiers: Collection[Tier] | None = None,
    ) -> list[Alert]: ...
    async def alerts_on(self, session_day: date) -> list[Alert]: ...
    async def add_digest(self, d: Digest) -> None: ...
    async def latest_digest(self) -> Digest | None: ...

    # ingest state
    def cached_rejects(self) -> IngestState | None: ...
    def queue_rejects(self, state: IngestState) -> None: ...
    async def get_ingest_state(self, key: str) -> IngestState | None: ...
    async def set_ingest_state(self, s: IngestState) -> None: ...

    # retention
    async def compact(
        self,
        kind: str,
        from_tier: int,
        to_tier: int,
        older_than: datetime,
        unset_fields: Sequence[str],
        *,
        skip_alerted: bool = False,
        non_alerted_fields: Sequence[str] = (),
    ) -> int:
        """``skip_alerted`` (stories only): leave every story that has an alert row untouched,
        at its old tier, for a later unconditional step [O-74]. With
        ``non_alerted_fields``, perform both steps as one queued operation."""
        ...

    async def expire(self, now: datetime) -> int: ...  # memory emulates TTL; Mongo no-op
