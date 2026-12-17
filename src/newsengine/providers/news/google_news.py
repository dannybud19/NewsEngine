"""Google News RSS search: the on-demand outlet enricher (ARCH 7.3, 10.4) [O-34, O-42, O-46].

``GET https://news.google.com/rss/search?q=<query> when:1h&hl=en-US&gl=US&ceid=US:en``.
Only called for enrichment candidates (P6b decides when), never polled. Links are Google
redirects, so the publisher comes from ``<source url="...">Name</source>``: the label and the
``source_url`` domain both go through ``outlet_key()``. Titles end in `` - Publisher``, which
is stripped. A 429 (often a CAPTCHA page) backs off for one hour: the error carries
``retry_after >= 3600`` and the caller's breaker opens for that long.
"""

from __future__ import annotations

import math
from datetime import datetime

import httpx

from newsengine.clock import Clock
from newsengine.models import NewsItem
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.news._feeds import parse_feed

SEARCH_URL = "https://news.google.com/rss/search"
BACKOFF_429_S = 3600.0


def _when(since: datetime, now: datetime) -> str:
    hours = max(1, math.ceil((now - since).total_seconds() / 3600))
    return f"when:{hours}h" if hours < 48 else f"when:{hours // 24}d"


class GoogleNews:
    name = "google_news"
    capabilities: frozenset[Capability] = frozenset({Capability.OUTLETS})

    def __init__(self, client: httpx.AsyncClient, *, clock: Clock, url: str = SEARCH_URL) -> None:
        self._client = client
        self._clock = clock
        self._url = url

    async def aclose(self) -> None:
        await self._client.aclose()

    async def outlets_for(self, query: str, since: datetime) -> list[NewsItem]:
        now = self._clock.now()
        resp = await fetch(
            self._client,
            self._url,
            params={
                "q": f"{query} {_when(since, now)}",
                "hl": "en-US",
                "gl": "US",
                "ceid": "US:en",
            },
            now=now,
            min_retry_after=BACKOFF_429_S,
        )
        out: list[NewsItem] = []
        for e in parse_feed(resp.content):
            published = e.published or now
            if published < since:
                continue
            title = e.title
            if e.source_title and title.endswith(f" - {e.source_title}"):
                title = title[: -len(f" - {e.source_title}")]
            out.append(
                NewsItem(
                    provider=self.name,
                    provider_id=e.guid or None,
                    url=e.link,
                    headline=title,
                    outlet_label=e.source_title,
                    published_at=published,
                    first_seen_at=now,
                    extra={"source_url": e.source_url} if e.source_url else {},
                )
            )
        return out
