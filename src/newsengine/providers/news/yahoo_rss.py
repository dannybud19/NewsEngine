"""Yahoo Finance per-ticker RSS (media chain #3) [O-34, research 02 s2.2].

``GET https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA&region=US&lang=en-US``: up to
~20 items per ticker; unofficial and keyless, so never the only live source. The feed has no
publisher field: the outlet is derived from the link (``outlet_key``), and Yahoo-hosted links
are an aggregator, not an outlet.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

import httpx

from newsengine.clock import Clock
from newsengine.models import NewsItem
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.news._feeds import parse_feed
from newsengine.providers.parsing import trim_snippet

FEED_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"


class YahooRss:
    name = "yahoo_rss"
    capabilities: frozenset[Capability] = frozenset({Capability.NEWS})

    def __init__(self, client: httpx.AsyncClient, *, clock: Clock, url: str = FEED_URL) -> None:
        self._client = client
        self._clock = clock
        self._url = url

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_news(
        self, tickers: Sequence[str], since: datetime, until: datetime | None = None
    ) -> list[NewsItem]:
        out: list[NewsItem] = []
        by_key: dict[str, int] = {}
        for ticker in (t.upper() for t in tickers):
            resp = await fetch(
                self._client,
                self._url,
                params={"s": ticker, "region": "US", "lang": "en-US"},
                now=self._clock.now(),
            )
            now = self._clock.now()
            for e in parse_feed(resp.content):
                published = e.published or now
                if published < since or (until is not None and published > until):
                    continue
                key = e.guid or e.link
                if key in by_key:  # same story under two tickers: merge the tags
                    i = by_key[key]
                    tags = tuple(sorted({*out[i].tickers, ticker}))
                    out[i] = out[i].model_copy(update={"tickers": tags})
                    continue
                by_key[key] = len(out)
                out.append(
                    NewsItem(
                        provider=self.name,
                        provider_id=e.guid or None,
                        url=e.link,
                        headline=e.title,
                        snippet=trim_snippet(e.summary),
                        outlet_label=None,
                        published_at=published,
                        first_seen_at=now,
                        tickers=(ticker,),
                    )
                )
        return out
