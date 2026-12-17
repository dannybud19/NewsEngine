"""Provider protocols and capabilities (ARCH 7.1) [research 06 section 16].

Adapter rules: adapters only translate (HTTP call, map status codes to
``reliability.errors``, parse into models with UTC timestamps, ``source=self.name``). No
retries, limits or breakers inside adapters: the failover chain owns those. Adapters take an
injected ``httpx.AsyncClient``, so tests pass a client with a respx mock or a
``ReplayTransport``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from newsengine.models import NewsItem, PriceBar, PriceQuote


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
    name: str
    capabilities: frozenset[Capability]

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
    name: str

    async def outlets_for(self, query: str, since: datetime) -> list[NewsItem]: ...  # on demand
