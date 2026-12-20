"""NewsPoller: primaries always, plus the top 2 media providers fanned in (ARCH 3.1, 6, 7.3)
[O-26, O-34, D-05, D-07].

Each ``tick(now)``:

1. Every primary (EDGAR, IR RSS) that is due is polled directly, whatever the media chain is
   doing. A failing primary is logged and retried next time; it never blocks the others.
2. If any media provider is due, the media chain's ``fan_in`` asks the top ``fan_in`` (2)
   healthy providers in config order; a provider that is healthy but not yet due on its own
   cadence takes its slot without a call (its cadence protects its free quota). So when
   Finnhub news fails, Massive and Yahoo are both polled that cycle.
3. Each item is normalised (``to_article``), scored by the relevance gate and exact-deduped
   via ``store.find_exact`` (provider id, url key, title key). A duplicate only adds its
   provider id and tickers to the stored article. Roundups are stored flagged ``roundup``
   (they never seed a story or count as an outlet) and are not returned.
4. Watermarks live in ``ingest_state`` under ``news:<provider>``; they advance only when that
   provider's poll succeeded, and hold our clock at that poll. The next poll asks from
   ``watermark - overlap`` (30 min, Massive 75 min) so late-indexed items are still caught.
   Polls are open-ended (``until=None``): future-dated items reach ``to_article``, which
   keeps them within 5 min and rejects them with a warning beyond that [O-32].
5. A URL rejected for a future timestamp is remembered (``ingest_state`` key
   ``poller:future_rejects``, so it survives a restart). When the same URL comes back later
   with a timestamp that now passes (a provider timezone bug: the "future" time has simply
   arrived, or the provider fixed it), it is dropped instead of surfacing as fresh breaking
   news [O-60(a)].

Returns the new relevant articles, oldest first.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from datetime import datetime, time, timedelta
from typing import Any

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import Article, IngestState, NewsItem, Session, url_key_for
from newsengine.news.normalise import MAX_FUTURE, canonical_url, to_article
from newsengine.news.outlets import ROUNDUP_FLAG
from newsengine.news.relevance import RelevanceGate
from newsengine.providers.base import Capability, NewsProvider
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import AllProvidersFailed, Offline, classify_http
from newsengine.reliability.limiter import ProviderLimiter
from newsengine.scheduling import Cadence
from newsengine.store.base import Store
from newsengine.store.ingest import (
    FUTURE_REJECTS_KEY,
    dump_rejects,
    merge_rejects,
    parse_rejects,
    prune_rejects,
)

log = get_logger(__name__)

DEFAULT_LOOKBACK = timedelta(hours=2)  # first poll ever, per provider
# How far behind the last successful poll the next one looks. The watermark is OUR clock at
# that poll (when we first saw its items), not the publisher's time, and providers index
# late: Massive updates hourly (research 02), the others lag minutes. Exact dedupe absorbs
# the repeats [review #15].
DEFAULT_OVERLAP = timedelta(minutes=30)
DEFAULT_OVERLAPS: Mapping[str, timedelta] = {"massive_news": timedelta(minutes=75)}

_ACTIVE = (time(4, 0), time(20, 0))  # research 02 s5: 04:00 to 20:00 ET
_FILING = (time(6, 0), time(22, 0))  # EDGAR accepts filings 06:00 to 22:00 ET

# ARCH 7.3 cadences (active / quiet seconds)
DEFAULT_CADENCES: Mapping[str, Cadence] = {
    "edgar": Cadence.news(60, 1800, window=_FILING),
    "ir_rss": Cadence.news(180, 1800, window=_ACTIVE),
    "finnhub_news": Cadence.news(120, 900, window=_ACTIVE),
    "massive_news": Cadence.news(900, 3600, window=_ACTIVE),
    "yahoo_rss": Cadence.news(300, 1800, window=_ACTIVE),
}


def state_key(provider: str) -> str:
    return f"news:{provider}"


class NewsPoller:
    def __init__(
        self,
        primaries: Sequence[NewsProvider],
        media_chain: FailoverChain[NewsProvider],
        store: Store,
        relevance: RelevanceGate,
        clock: Clock,
        cadences: Mapping[str, Cadence] | None = None,
        *,
        fan_in: int = 2,
        limiters: Mapping[str, ProviderLimiter] | None = None,
        seed: int = 17,
        lookback: timedelta = DEFAULT_LOOKBACK,
        overlaps: Mapping[str, timedelta] | None = None,
    ) -> None:
        self.primaries = list(primaries)
        self.media_chain = media_chain
        self.store = store
        self._future_rejects: dict[str, datetime] = {}
        self.relevance = relevance
        self.clock = clock
        self.cadences = dict(DEFAULT_CADENCES if cadences is None else cadences)
        self.fan_in = fan_in
        self.limiters = dict(limiters or {})
        self.lookback = lookback
        self.overlaps = dict(DEFAULT_OVERLAPS if overlaps is None else overlaps)
        self._restored: set[str] = set()
        self._rng = random.Random(seed)
        self._due: dict[str, datetime] = {}

    # ------------------------------------------------------------ schedule
    def _is_due(self, name: str, now: datetime) -> bool:
        return now >= self._due.get(name, now)

    def _schedule(self, name: str, now: datetime) -> None:
        cadence = self.cadences.get(name)
        nxt = cadence.next_due(now, Session.REGULAR, self._rng) if cadence else None
        # news cadences do not depend on the session (quiet hours never stop polling)
        self._due[name] = nxt if nxt is not None else now + timedelta(minutes=30)

    def next_due(self, now: datetime) -> datetime:
        names = [p.name for p in self.primaries] + [p.name for p in self.media_chain.providers]
        return min((self._due.get(n, now) for n in names), default=now)

    # ------------------------------------------------------------ watermarks
    async def _since(self, name: str, now: datetime) -> datetime:
        st = await self.store.get_ingest_state(state_key(name))
        if st is None or st.watermark is None:
            return now - self.lookback
        return st.watermark - self.overlap(name)

    def overlap(self, name: str) -> timedelta:
        return self.overlaps.get(name, DEFAULT_OVERLAP)

    async def _restore_cursor(self, p: NewsProvider) -> None:
        """Providers with their own sub-cursors (IR RSS per-feed watermarks) get them back
        from ``ingest_state.cursor`` once, so a restart does not forget a feed's outage."""
        restore = getattr(p, "restore_cursor", None)
        if restore is None or p.name in self._restored:
            return
        self._restored.add(p.name)
        st = await self.store.get_ingest_state(state_key(p.name))
        if st is not None and st.cursor:
            restore(st.cursor)

    def _cursor_of(self, name: str, fallback: str | None) -> str | None:
        p = next((x for x in self.primaries if x.name == name), None)
        get = getattr(p, "cursor", None) if p is not None else None
        return get() if callable(get) else fallback

    async def _ok(self, name: str, now: datetime) -> None:
        st = await self.store.get_ingest_state(state_key(name))
        await self.store.set_ingest_state(
            IngestState(
                key=state_key(name),
                last_success=now,
                watermark=now,
                cursor=self._cursor_of(name, st.cursor if st else None),
                consecutive_failures=0,
                last_error=None,
            )
        )

    async def _failed(self, name: str, exc: BaseException) -> None:
        st = await self.store.get_ingest_state(state_key(name))
        await self.store.set_ingest_state(
            IngestState(
                key=state_key(name),
                last_success=st.last_success if st else None,
                watermark=st.watermark if st else None,
                cursor=self._cursor_of(name, st.cursor if st else None),
                consecutive_failures=(st.consecutive_failures if st else 0) + 1,
                last_error=f"{type(exc).__name__}: {exc}"[:200],
            )
        )

    # ------------------------------------------------------------ polling
    async def _poll_primary(
        self, p: NewsProvider, tickers: Sequence[str], now: datetime
    ) -> list[NewsItem]:
        if not p.capabilities:  # disabled (e.g. EDGAR without SEC_USER_AGENT)
            return []
        await self._restore_cursor(p)
        since = await self._since(p.name, now)
        limiter = self.limiters.get(p.name)
        try:
            if limiter is not None:
                async with limiter:
                    items = await p.get_news(tickers, since, None)
            else:
                items = await p.get_news(tickers, since, None)
        except Exception as exc:
            err = classify_http(exc, now=now)
            log.warning("news.primary_failed", provider=p.name, error=type(err).__name__)
            await self._failed(p.name, err)
            return []
        await self._ok(p.name, now)
        return items

    async def _poll_media(self, tickers: Sequence[str], now: datetime) -> list[NewsItem]:
        polled: set[str] = set()

        async def op(p: NewsProvider) -> list[NewsItem]:
            if not self._is_due(p.name, now):
                return []  # healthy, but not due on its own cadence: keeps its slot
            polled.add(p.name)
            return await p.get_news(tickers, await self._since(p.name, now), None)

        try:
            results = await self.media_chain.fan_in(op, Capability.NEWS, n=self.fan_in)
        except (AllProvidersFailed, Offline) as exc:
            log.warning("news.media_failed", error=type(exc).__name__, detail=str(exc))
            results = []
        for name, err in self.media_chain.last_results:
            if err is not None:
                await self._failed(name, err)
        out: list[NewsItem] = []
        for items, name in results:
            if name in polled:
                await self._ok(name, now)
                self._schedule(name, now)
                out.extend(items)
        return out

    async def tick(self, now: datetime | None = None) -> list[Article]:
        articles, rejects = await self.poll(now)
        await self.save_rejects(rejects)
        return articles

    async def poll(self, now: datetime | None = None) -> tuple[list[Article], IngestState | None]:
        """Live callers publish the articles before saving the optional reject cursor."""
        now = now or self.clock.now()
        tickers = self.relevance.symbols
        items: list[NewsItem] = []
        for p in self.primaries:
            if self._is_due(p.name, now):
                items.extend(await self._poll_primary(p, tickers, now))
                self._schedule(p.name, now)
        if any(self._is_due(p.name, now) for p in self.media_chain.providers):
            items.extend(await self._poll_media(tickers, now))
        return await self._ingest(items)

    # ------------------------------------------------------------ ingest
    async def ingest(self, items: Sequence[NewsItem]) -> list[Article]:
        """Normalise, gate and exact-dedupe ``items``; return the new relevant articles."""
        articles, rejects = await self._ingest(items)
        await self.save_rejects(rejects)
        return articles

    async def _ingest(self, items: Sequence[NewsItem]) -> tuple[list[Article], IngestState | None]:
        new: list[Article] = []
        now = self.clock.now()
        rejects, stored = await self._load_future_rejects(now)
        for item in sorted(items, key=lambda i: (i.published_at, i.provider, i.url)):
            try:
                url_key = url_key_for(canonical_url(item.url)) if item.url.strip() else None
            except ValueError:
                # An invalid host or port must not strand earlier articles before clustering.
                log.warning("news.malformed_url", provider=item.provider)
                continue
            if url_key is not None and url_key in rejects:
                rejects[url_key] = now  # still being served: keep remembering it
                if item.published_at <= now + MAX_FUTURE:
                    log.info("news.future_reject_suppressed", provider=item.provider, url=item.url)
                continue
            article = to_article(item, self.clock)
            if article is None:
                if url_key is not None and item.published_at > now + MAX_FUTURE:
                    rejects[url_key] = now
                continue
            scores = self.relevance.score(item)
            roundup = self.relevance.is_roundup(item)
            keep = self.relevance.primary_tickers(item)
            if not keep and not roundup:
                continue
            article.relevance = {k: float(v) for k, v in sorted(scores.items())}
            article.tickers = sorted(keep or self.relevance.watched_tags(item) or scores)
            if roundup:
                article.flags = [*article.flags, ROUNDUP_FLAG]
            existing = await self.store.find_exact(
                article.provider_ids[0], article.id, article.title_key
            )
            if existing is not None:
                await self.store.upsert_article(_merge(existing, article))
                continue
            if await self.store.upsert_article(article) and not roundup:
                new.append(article)
        prune_rejects(rejects, now)
        if rejects == stored:
            return new, None
        return new, IngestState(
            key=FUTURE_REJECTS_KEY, last_success=now, watermark=now, cursor=dump_rejects(rejects)
        )

    async def restore_rejects(self, state: IngestState) -> None:
        """Use a snapshot immediately, even while its storage copy is pending."""
        try:
            self._future_rejects = parse_rejects(state.cursor)
        except ValueError:
            log.warning("news.future_rejects_unreadable")
            return
        await self.save_rejects(state)

    async def _load_future_rejects(
        self, now: datetime
    ) -> tuple[dict[str, datetime], dict[str, datetime]]:
        """(url key -> when we last saw it rejected, what the store holds).

        The store is read on every ingest and merged with what this process has seen: a
        poller that started while Mongo was down begins with an empty memory, and the stored
        one only shows up after the store's warm-up. Expired entries are dropped before any
        lookup, so a URL is suppressed for the TTL after its last sighting and no longer."""
        stored: dict[str, datetime] = {}
        st = await self.store.get_ingest_state(FUTURE_REJECTS_KEY)
        try:
            stored = parse_rejects(st.cursor if st is not None else None)
        except ValueError:
            log.warning("news.future_rejects_unreadable")
        rejects = merge_rejects(stored, self._future_rejects)
        prune_rejects(rejects, now)
        self._future_rejects = rejects
        return rejects, stored

    async def save_rejects(self, state: IngestState | None) -> None:
        if state is None:
            return
        queue = getattr(self.store, "queue_rejects", None)
        if queue is not None:
            queue(state)
            return
        started = self.clock.mono()
        try:
            await self.store.set_ingest_state(state)
        except Exception as exc:
            # _future_rejects remains ahead of storage. Retry on the next poll.
            log.warning("news.reject_save_failed", error=type(exc).__name__)
        elapsed = self.clock.mono() - started
        if elapsed >= 1:
            log.warning("news.reject_save_slow", seconds=elapsed)


def _merge(existing: Article, dup: Article) -> Article:
    """An exact duplicate never creates an article: it adds provider ids and tickers."""
    update: dict[str, Any] = {
        "provider_ids": sorted({*existing.provider_ids, *dup.provider_ids}),
        "tickers": sorted({*existing.tickers, *dup.tickers}),
        "relevance": {
            k: max(existing.relevance.get(k, 0.0), dup.relevance.get(k, 0.0))
            for k in {*existing.relevance, *dup.relevance}
        },
    }
    if existing.snippet is None and dup.snippet is not None:
        update["snippet"] = dup.snippet
    if existing.event_type is None and dup.event_type is not None:
        update["event_type"] = dup.event_type
        update["type_confidence"] = dup.type_confidence
    return existing.model_copy(update=update)
