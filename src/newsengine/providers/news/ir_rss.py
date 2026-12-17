"""Company newsroom / IR RSS feeds (primary, always polled) [O-34, research 02 s2.2].

One or more feeds per ticker from config (``tickers[].ir_feeds``). Each feed belongs to one
company, so items are tagged with that ticker and marked ``source_kind="company"``: they
confirm the event but add no outlet weight (O-23). A feed that fails is skipped for this
poll; the poll fails only when every feed failed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

import httpx

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import NewsItem
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.news._feeds import parse_feed
from newsengine.providers.parsing import trim_snippet
from newsengine.reliability.errors import ProviderError
from newsengine.taxonomy import SourceKind

log = get_logger(__name__)


class IrRss:
    name = "ir_rss"

    def __init__(
        self,
        client: httpx.AsyncClient,
        feeds: Mapping[str, Sequence[str]],
        *,
        clock: Clock,
    ) -> None:
        self._client = client
        self._clock = clock
        self.feeds = {t.upper(): list(urls) for t, urls in feeds.items() if urls}
        self.capabilities: frozenset[Capability] = (
            frozenset({Capability.NEWS}) if self.feeds else frozenset()
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _feed(self, ticker: str, url: str, since: datetime) -> list[NewsItem]:
        resp = await fetch(self._client, url, now=self._clock.now())
        now = self._clock.now()
        out = []
        for e in parse_feed(resp.content):
            published = e.published or now
            if published < since:
                continue
            out.append(
                NewsItem(
                    provider=self.name,
                    provider_id=e.guid or e.link,
                    url=e.link,
                    headline=e.title,
                    snippet=trim_snippet(e.summary),
                    outlet_label=None,
                    published_at=published,
                    first_seen_at=now,
                    tickers=(ticker,),
                    source_kind=SourceKind.COMPANY,
                    extra={"feed": url},
                )
            )
        return out

    async def get_news(
        self, tickers: Sequence[str], since: datetime, until: datetime | None = None
    ) -> list[NewsItem]:
        out: list[NewsItem] = []
        errors: list[ProviderError] = []
        attempted = 0
        for ticker in (t.upper() for t in tickers):
            for url in self.feeds.get(ticker, []):
                attempted += 1
                try:
                    items = await self._feed(ticker, url, since)
                except ProviderError as exc:
                    log.info("ir_rss.feed_failed", ticker=ticker, error=type(exc).__name__)
                    errors.append(exc)
                    continue
                out.extend(i for i in items if until is None or i.published_at <= until)
        if attempted and len(errors) == attempted:
            raise errors[-1]
        return out
