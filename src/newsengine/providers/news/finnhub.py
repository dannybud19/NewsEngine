"""Finnhub company news and market news (media chain #1) [O-34, research 02 s2.2].

- ``GET https://finnhub.io/api/v1/company-news?symbol=NVDA&from=YYYY-MM-DD&to=YYYY-MM-DD``:
  one call per ticker; ``from``/``to`` are dates, so every poll returns the whole day and
  items are de-duplicated on Finnhub's ``id`` (across tickers in one call, and across polls).
- ``GET /api/v1/news?category=general|merger&minId=N``: market feeds, incremental via
  ``minId``, at most every 5 min (research 02 s5).
- The key goes in the ``X-Finnhub-Token`` header, never the URL, so recordings stay clean.

Response item: ``{category, datetime (unix s), headline, id, image, related, source, summary,
url}``. ``source`` is Finnhub's publisher label; ``summary`` is trimmed to a snippet.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import datetime, timedelta
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import NewsItem, ny_date
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.parsing import parse_ts, trim_snippet
from newsengine.reliability.errors import BadData, ProviderError

log = get_logger(__name__)

BASE_URL = "https://finnhub.io/api/v1"
SEEN_IDS_MAX = 5000


class FinnhubNews:
    name = "finnhub_news"

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str | None,
        *,
        clock: Clock,
        market_categories: Sequence[str] = ("general", "merger"),
        market_interval_s: float = 300.0,
        base_url: str = BASE_URL,
        limiter: AbstractAsyncContextManager[Any] | None = None,
    ) -> None:
        self._client = client
        # the Finnhub key's one limit, shared with the quote adapter and acquired per HTTP
        # call, like FinnhubPrice [O-59, O-68]; the news chain gets no finnhub limiter
        self.limiter = limiter
        self._key = api_key or None
        self._clock = clock
        self._base = base_url.rstrip("/")
        self.market_categories = tuple(market_categories)
        self.market_interval_s = market_interval_s  # research 02 s5: every 5 min
        self._market_due: datetime | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._min_id: dict[str, int] = {}
        self.capabilities: frozenset[Capability] = (
            frozenset({Capability.NEWS, Capability.NEWS_SINCE}) if self._key else frozenset()
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------ helpers
    def _headers(self) -> dict[str, str]:
        return {"X-Finnhub-Token": self._key} if self._key else {}

    async def _get_list(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        async with self.limiter or nullcontext():
            resp = await fetch(
                self._client,
                f"{self._base}{path}",
                params=params,
                headers=self._headers(),
                now=self._clock.now(),
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise BadData(f"finnhub news: bad JSON: {exc}") from exc
        if not isinstance(data, list):
            raise BadData(f"finnhub news: expected a list, got {type(data).__name__}")
        return [d for d in data if isinstance(d, dict)]

    def _remember(self, item_id: str) -> bool:
        """True the first time an id is seen (bounded memory)."""
        if item_id in self._seen:
            self._seen.move_to_end(item_id)
            return False
        self._seen[item_id] = None
        while len(self._seen) > SEEN_IDS_MAX:
            self._seen.popitem(last=False)
        return True

    def _to_item(self, raw: dict[str, Any], tickers: tuple[str, ...]) -> NewsItem | None:
        try:
            published = parse_ts(raw["datetime"], "unix")
            url = str(raw["url"])
            headline = str(raw["headline"])
        except (KeyError, TypeError, ValueError):
            return None
        if not url or not headline or published.timestamp() <= 0:
            return None
        return NewsItem(
            provider=self.name,
            provider_id=str(raw.get("id")) if raw.get("id") is not None else None,
            url=url,
            headline=headline,
            snippet=trim_snippet(raw.get("summary")),
            outlet_label=(raw.get("source") or None),
            published_at=published,
            first_seen_at=self._clock.now(),
            tickers=tickers,
            extra={"category": raw.get("category")} if raw.get("category") else {},
        )

    # ------------------------------------------------------------ API
    async def get_news(
        self, tickers: Sequence[str], since: datetime, until: datetime | None = None
    ) -> list[NewsItem]:
        """Company news for ``tickers`` plus, every ``market_interval_s``, the market feeds.

        Ids are committed to the seen-set only after the company-news calls all succeeded, so
        a failed poll is repeated in full next time. A market-feed failure is logged and
        isolated: the company items are still returned and the feed's ``minId`` is not moved,
        so the market items come back on the next poll [review #15].
        """
        now = self._clock.now()
        to_day = ny_date(until or now)
        by_id: dict[str, tuple[dict[str, Any], set[str]]] = {}
        order: list[str] = []
        for ticker in tickers:
            rows = await self._get_list(
                "/company-news",
                {"symbol": ticker, "from": ny_date(since).isoformat(), "to": to_day.isoformat()},
            )
            for raw in rows:
                key = str(raw.get("id") or raw.get("url") or "")
                if not key:
                    continue
                if key not in by_id:
                    by_id[key] = (raw, set())
                    order.append(key)
                by_id[key][1].add(ticker.upper())
        out: list[NewsItem] = []
        keys: list[str] = []
        for key in order:
            raw, tagged = by_id[key]
            item = self._to_item(raw, tuple(sorted(tagged)))
            if item is None or item.published_at < since:
                continue
            # no upper bound when ``until`` is None: future-dated items reach to_article, which
            # keeps them within 5 min and rejects them with a warning beyond that [O-32]
            if until is not None and item.published_at > until:
                continue
            if key not in self._seen:
                out.append(item)
                keys.append(key)
        self._commit(keys)
        if self.market_categories and (self._market_due is None or now >= self._market_due):
            ok = True
            for category in self.market_categories:
                try:
                    items = await self.market_news(category)
                except ProviderError as exc:
                    ok = False
                    log.warning(
                        "finnhub_news.market_failed", category=category, error=type(exc).__name__
                    )
                    continue
                out.extend(i for i in items if i.published_at >= since)
            if ok:
                self._market_due = now + timedelta(seconds=self.market_interval_s)
        return out

    def _commit(self, keys: Sequence[str]) -> None:
        for key in keys:
            self._remember(key)

    async def market_news(self, category: str = "general") -> list[NewsItem]:
        """Market feed (no ticker tags; the relevance gate decides). Later calls send
        ``minId``; the cursor and the seen-set move only after the call succeeded."""
        params: dict[str, Any] = {"category": category}
        if category in self._min_id:
            params["minId"] = self._min_id[category]
        rows = await self._get_list("/news", params)
        out: list[NewsItem] = []
        keys: list[str] = []
        max_id = self._min_id.get(category, 0)
        for raw in rows:
            rid = raw.get("id")
            if isinstance(rid, int):
                max_id = max(max_id, rid)
            item = self._to_item(raw, ())
            key = str(rid or (item.url if item else ""))
            if item is not None and key not in self._seen and key not in keys:
                out.append(item)
                keys.append(key)
        self._commit(keys)
        if max_id:
            self._min_id[category] = max_id
        return out
