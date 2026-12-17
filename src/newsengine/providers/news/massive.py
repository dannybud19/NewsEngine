"""Massive (formerly Polygon) ticker news (media chain #2, deep backfill) [O-34, research 02].

``GET https://api.massive.com/v2/reference/news?ticker=NVDA&published_utc.gte=...&order=desc
&sort=published_utc&limit=50``. Data updates hourly on every plan and the free tier allows
5 calls/min, so this is failover and backfill, not the fast path. The key goes in an
``Authorization: Bearer`` header, never the URL.

Result item: ``{id, publisher{name, homepage_url}, title, author, published_utc (RFC3339),
article_url, tickers[], description, keywords[], insights[]}``. ``tickers`` (often several)
and ``publisher.name`` are carried into the item; ``description`` becomes the snippet.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.models import NewsItem
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.parsing import parse_ts, trim_snippet
from newsengine.reliability.errors import BadData

BASE_URL = "https://api.massive.com"


class MassiveNews:
    name = "massive_news"

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str | None,
        *,
        clock: Clock,
        base_url: str = BASE_URL,
        limit: int = 50,
    ) -> None:
        self._client = client
        self._key = api_key or None
        self._clock = clock
        self._base = base_url.rstrip("/")
        self.limit = limit
        self.capabilities: frozenset[Capability] = (
            frozenset({Capability.NEWS, Capability.NEWS_SINCE}) if self._key else frozenset()
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _to_item(self, raw: dict[str, Any]) -> NewsItem | None:
        try:
            published = parse_ts(str(raw["published_utc"]), "rfc3339")
            url = str(raw["article_url"])
            title = str(raw["title"])
        except (KeyError, ValueError):
            return None
        publisher = raw.get("publisher") or {}
        extra: dict[str, Any] = {}
        if publisher.get("homepage_url"):
            extra["source_url"] = str(publisher["homepage_url"])
        if raw.get("keywords"):
            extra["keywords"] = list(raw["keywords"])[:10]
        tickers = tuple(str(t).upper() for t in raw.get("tickers") or [])
        return NewsItem(
            provider=self.name,
            provider_id=str(raw["id"]) if raw.get("id") else None,
            url=url,
            headline=title,
            snippet=trim_snippet(raw.get("description")),
            outlet_label=publisher.get("name") or None,
            published_at=published,
            first_seen_at=self._clock.now(),
            tickers=tickers,
            extra=extra,
        )

    async def get_news(
        self, tickers: Sequence[str], since: datetime, until: datetime | None = None
    ) -> list[NewsItem]:
        out: list[NewsItem] = []
        seen: set[str] = set()
        for ticker in tickers:
            params: dict[str, Any] = {
                "ticker": ticker.upper(),
                "published_utc.gte": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "order": "desc",
                "sort": "published_utc",
                "limit": self.limit,
            }
            if until is not None:
                params["published_utc.lte"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")
            resp = await fetch(
                self._client,
                f"{self._base}/v2/reference/news",
                params=params,
                headers={"Authorization": f"Bearer {self._key}"} if self._key else None,
                now=self._clock.now(),
            )
            try:
                data = resp.json()
            except ValueError as exc:
                raise BadData(f"massive news: bad JSON: {exc}") from exc
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                raise BadData("massive news: no results list")
            for raw in results:
                if not isinstance(raw, dict):
                    continue
                item = self._to_item(raw)
                if item is None or item.published_at < since:
                    continue
                key = item.provider_id or item.url
                if key in seen:
                    continue
                seen.add(key)
                out.append(item)
        return out
