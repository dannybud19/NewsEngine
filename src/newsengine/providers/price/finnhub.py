"""Finnhub ``/quote`` adapter, the primary price source (ARCH 7.2) [O-20, research 01].

``GET https://finnhub.io/api/v1/quote?symbol=NVDA`` with the key in the ``X-Finnhub-Token``
header (never in the URL, so it cannot leak into logs; the recorder drops it anyway).
Response: ``{"c": last, "d": change, "dp": change %, "h", "l", "o", "pc": previous close,
"t": unix seconds}``. One call per symbol (5 per poll, well inside 60/min).

- ``c == 0`` and ``t == 0`` is Finnhub's answer for an unknown symbol: :class:`BadData`.
- ``pc`` is undated, so ``prev_close_date`` stays None: it is a cross-check only, never the
  pinned reference (a provider can still serve the day-before close at 04:00 ET) [O-39].
- Rate limit: one call per symbol, so a 5-ticker poll is 5 HTTP calls. Pass the Finnhub
  ``limiter`` (the same object the ``finnhub_news`` adapter uses: one key, one limit) and it
  is acquired per HTTP call; do not also give the chain a ``finnhub`` limiter, or calls are
  counted twice [review #16 item 9, O-54].
- Bars (``/stock/candle``) are not on the free tier, so there is no ``BARS`` capability.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.market.calendar import MarketCalendar
from newsengine.market.sessions import is_extended
from newsengine.models import PriceBar, PriceQuote
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.price.common import check_quotes
from newsengine.reliability.errors import BadData, ProviderError

BASE_URL = "https://finnhub.io/api/v1"


class FinnhubPrice:
    name = "finnhub"
    capabilities: frozenset[Capability] = frozenset({Capability.QUOTE})

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        *,
        clock: Clock,
        calendar: MarketCalendar,
        stale_after_s: float = 180.0,
        extended_stale_after_s: float = 1800.0,
        base_url: str = BASE_URL,
        limiter: AbstractAsyncContextManager[Any] | None = None,
    ) -> None:
        self.client = client
        self._key = api_key
        self.clock = clock
        self.calendar = calendar
        self.stale_after_s = stale_after_s
        self.extended_stale_after_s = extended_stale_after_s
        self.base_url = base_url.rstrip("/")
        self.limiter = limiter

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        async with self.limiter or nullcontext():
            resp = await fetch(
                self.client,
                f"{self.base_url}{path}",
                params=params,
                headers={"X-Finnhub-Token": self._key},
                now=self.clock.now(),
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise BadData(f"finnhub: malformed JSON: {exc}", provider=self.name) from exc

    def parse_quote(self, ticker: str, body: Any) -> PriceQuote:
        if not isinstance(body, dict):
            raise BadData(f"finnhub: {ticker}: expected an object", provider=self.name)
        try:
            price = float(body.get("c") or 0)
            ts = int(body.get("t") or 0)
            pc = float(body.get("pc") or 0)
        except (TypeError, ValueError) as exc:
            raise BadData(f"finnhub: {ticker}: {exc}", provider=self.name) from exc
        if price <= 0 or ts <= 0:
            raise BadData(f"finnhub: {ticker}: empty quote (unknown symbol?)", provider=self.name)
        now = self.clock.now()
        session = self.calendar.session_at(now)
        return PriceQuote(
            ticker=ticker,
            price=price,
            prev_close=pc if pc > 0 else None,
            observed_at=datetime.fromtimestamp(ts, UTC),
            fetched_at=now,
            source=self.name,
            session=session,
            is_extended=is_extended(session),
        )

    async def get_quotes(self, tickers: Sequence[str]) -> list[PriceQuote]:
        quotes = []
        for ticker in tickers:
            body = await self._get("/quote", {"symbol": ticker})
            quotes.append(self.parse_quote(ticker, body))
        return check_quotes(
            quotes,
            now=self.clock.now(),
            calendar=self.calendar,
            stale_after_s=self.stale_after_s,
            extended_stale_after_s=self.extended_stale_after_s,
            provider=self.name,
        )

    async def get_bars(
        self, ticker: str, start: datetime, end: datetime, res: str = "5m"
    ) -> list[PriceBar]:
        raise ProviderError("finnhub: candles are not on the free tier", provider=self.name)

    async def aclose(self) -> None:
        await self.client.aclose()
