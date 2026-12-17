"""Provider protocols and shared adapter helpers (ARCH 7.1) [research 06 section 16].

Adapters only translate: one HTTP call (or library call), status codes mapped to
``reliability.errors``, bodies parsed into models with UTC timestamps and ``source=self.name``.
No retries, limits or breakers inside adapters; the :class:`FailoverChain` owns those.

The one rule every price adapter shares is :func:`check_quotes`: a provider timestamp more than
5 min in the future is bad data [O-32], and one older than the stale limit while the market is
open is :class:`StaleData`, so the chain moves on to the next provider [O-26].
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, runtime_checkable

from newsengine.market.calendar import MarketCalendar
from newsengine.models import NewsItem, PriceBar, PriceQuote, Session
from newsengine.reliability.errors import BadData, StaleData

MAX_FUTURE = timedelta(minutes=5)  # O-32: reject, never clamp


class Capability(StrEnum):
    QUOTE = "quote"
    BARS = "bars"
    EXTENDED = "extended_hours"
    NEWS = "news"
    NEWS_SINCE = "news_since"
    FILINGS = "filings"
    OUTLETS = "outlet_count"


@runtime_checkable
class Provider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def capabilities(self) -> frozenset[Capability]: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class PriceProvider(Provider, Protocol):
    async def get_quotes(self, tickers: Sequence[str]) -> list[PriceQuote]: ...

    async def get_bars(
        self, ticker: str, start: datetime, end: datetime, res: str = "5m"
    ) -> list[PriceBar]: ...


@runtime_checkable
class NewsProvider(Provider, Protocol):
    async def get_news(
        self, tickers: Sequence[str], since: datetime, until: datetime | None = None
    ) -> list[NewsItem]: ...


@runtime_checkable
class OutletEnricher(Protocol):
    @property
    def name(self) -> str: ...

    async def outlets_for(self, query: str, since: datetime) -> list[NewsItem]: ...


def stale_limit_s(session: Session, stale_after_s: float, extended_stale_after_s: float) -> float:
    return extended_stale_after_s if session in (Session.PRE, Session.POST) else stale_after_s


def check_quotes(
    quotes: Sequence[PriceQuote],
    *,
    now: datetime,
    calendar: MarketCalendar,
    stale_after_s: float,
    extended_stale_after_s: float,
    provider: str,
) -> list[PriceQuote]:
    """Raise :class:`BadData` for future timestamps and :class:`StaleData` (carrying the
    quotes) for any quote older than the session's stale limit while the market is open.
    When the market is closed the last close is the right answer, so nothing is stale."""
    if not quotes:
        raise BadData(f"{provider}: no quotes in the response", provider=provider)
    for q in quotes:
        if q.observed_at - now > MAX_FUTURE:
            raise BadData(
                f"{provider}: {q.ticker} timestamp {q.observed_at.isoformat()} is in the future",
                provider=provider,
            )
    session = calendar.session_at(now)
    if session is Session.CLOSED:
        return list(quotes)
    limit = stale_limit_s(session, stale_after_s, extended_stale_after_s)
    old = [q.ticker for q in quotes if (now - q.observed_at).total_seconds() > limit]
    if old:
        raise StaleData(
            f"{provider}: quotes older than {limit:.0f} s for {','.join(old)}",
            data=list(quotes),
            provider=provider,
        )
    return list(quotes)
