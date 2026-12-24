"""Company newsroom / IR RSS feeds (primary, always polled) [O-34, research 02 s2.2].

One or more feeds per ticker from config (``tickers[].ir_feeds``). Each feed belongs to one
company, so items are tagged with that ticker and marked ``source_kind="company"``: they
confirm the event but add no outlet weight (O-23). A feed that fails is skipped for this
poll; the poll fails only when every feed failed.

Per-feed watermarks [review #15]: the poller's watermark is shared by all feeds, so a feed
that fails keeps the ``since`` it still owes (``_pending``) and asks from there until it
succeeds. ``cursor()`` / ``restore_cursor()`` let the poller persist that in
``ingest_state.cursor`` across restarts. Items of a feed that is catching up like this carry
``extra["overdue"]``, so the poller can tell news from before a gap from live news.
"""

from __future__ import annotations

import json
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
        self._pending: dict[str, datetime] = {}  # feed url -> since it still owes
        self.capabilities: frozenset[Capability] = (
            frozenset({Capability.NEWS}) if self.feeds else frozenset()
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _feed(self, ticker: str, url: str, since: datetime) -> list[NewsItem]:
        resp = await fetch(self._client, url, now=self._clock.now())
        now = self._clock.now()
        extra = {"feed": url, "overdue": True} if url in self._pending else {"feed": url}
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
                    extra=extra,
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
                feed_since = min(since, self._pending.get(url, since))
                try:
                    items = await self._feed(ticker, url, feed_since)
                except ProviderError as exc:
                    if url not in self._pending:  # once per outage
                        log.info("ir_rss.feed_failed", ticker=ticker, error=type(exc).__name__)
                    errors.append(exc)
                    self._pending[url] = feed_since
                    continue
                self._pending.pop(url, None)
                out.extend(i for i in items if until is None or i.published_at <= until)
        if attempted and len(errors) == attempted:
            raise errors[-1]
        return out

    # ------------------------------------------------------------ per-feed cursor
    def cursor(self) -> str | None:
        if not self._pending:
            return None
        return json.dumps({u: t.isoformat() for u, t in sorted(self._pending.items())})

    def restore_cursor(self, cursor: str) -> None:
        try:
            data = json.loads(cursor)
            self._pending = {str(u): datetime.fromisoformat(t) for u, t in data.items()}
        except (ValueError, AttributeError, TypeError):
            log.warning("ir_rss.bad_cursor")
