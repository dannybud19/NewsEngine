"""NewsPoller: primaries always, plus the top 2 media providers fanned in (ARCH 3.1, 6, 7.3)
[O-26, O-34, D-05, D-07].

Each ``tick(now)``:

1. Every primary (EDGAR, IR RSS) that is due is polled directly, whatever the media chain is
   doing. A failing primary is logged and retried next time; it never blocks the others.
2. If a media provider is due, the media chain's ``fan_in`` asks the top ``fan_in`` (2)
   healthy providers in config order; a provider that is healthy but not yet due on its own
   cadence takes its slot without a call (its cadence protects its free quota). So when
   Finnhub news fails, Massive and Yahoo are both polled that cycle. A source that fails is
   tried again within 60 s, and its outage is logged once, not on every try.
3. Each item is normalised (``to_article``), scored by the relevance gate and exact-deduped
   via ``store.find_exact`` (provider id, url key, title key). A duplicate only adds its
   provider id and tickers to the stored article. Roundups are stored flagged ``roundup``
   (they never seed a story or count as an outlet) and are not returned.
4. Watermarks live in ``ingest_state`` under ``news:<provider>``; they advance only when that
   provider's poll succeeded, and hold our clock at that poll. The next poll asks from
   ``watermark - overlap`` (3 h) so late-indexed items are still caught.
   Polls are open-ended (``until=None``): future-dated items reach ``to_article``, which
   keeps them within 5 min and rejects them with a warning beyond that [O-32].
5. A URL rejected for a future timestamp is remembered (``ingest_state`` key
   ``poller:future_rejects``, so it survives a restart). When the same URL comes back later
   with a timestamp that now passes (a provider timezone bug: the "future" time has simply
   arrived, or the provider fixed it), it is dropped instead of surfacing as fresh breaking
   news [O-60(a)].

6. News from a gap (a sleep, a restart) belongs in the digest and is never pushed as live
   [D-10, O-87]. ``hold``: when the catch-up gave up, live polls do not look back past the end
   of the gap. ``gap_done``: when it worked but one source failed in it, that source still
   reads the gap on its next good poll, and ``split_gap`` hands those articles over apart. The
   end of the gap is stored, so a quick restart does not forget what a source owes. News that
   a working source lists only after the wake is live news, whenever it was published.

Returns the new relevant articles, oldest first.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from datetime import datetime, time, timedelta
from typing import Any

from newsengine.clock import Clock
from newsengine.logging import get_logger, mask_text
from newsengine.models import Article, IngestState, NewsItem, Session, url_key_for
from newsengine.news.normalise import (
    MAX_FIRST_SIGHT_AGE,
    MAX_FUTURE,
    canonical_url,
    to_article,
)
from newsengine.news.outlets import ROUNDUP_FLAG
from newsengine.news.relevance import RelevanceGate
from newsengine.providers.base import Capability, NewsProvider
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import (
    AllProvidersFailed,
    Offline,
    RateLimited,
    classify_http,
)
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
from newsengine.store.mongo import MongoStore

log = get_logger(__name__)

DEFAULT_LOOKBACK = timedelta(hours=2)  # first poll ever, per provider
# How far behind the last successful poll the next one looks. The watermark is OUR clock at
# that poll (when we first saw its items), not the publisher's time, and providers index
# late: Massive updates hourly (research 02), a feed can lag 40 minutes. Exact dedupe absorbs
# the repeats [review #15, O-87].
DEFAULT_OVERLAP = timedelta(hours=3)
# The first look back after a start is shorter: without Mongo the rows from before the restart
# are gone, and re-reading hours of old headlines could announce a story twice.
RESTART_OVERLAP = timedelta(minutes=30)
RESTART_OVERLAPS: Mapping[str, timedelta] = {"massive_news": timedelta(minutes=75)}
RETRY = timedelta(seconds=60)  # a failed source is tried again after at most this long
MAX_RETRY_AFTER = timedelta(minutes=15)  # ... unless it asked us to wait (Retry-After)
GAP_KEY = "poller:gap_end"  # ingest_state row: end of the last gap, kept across a restart
MEDIA = "media"  # schedule key of the media chain: when any of its providers is next needed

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
        self.overlaps = dict(overlaps or {})
        self._restored: set[str] = set()
        self._rng = random.Random(seed)
        self._due: dict[str, datetime] = {}
        self._floors: dict[str, datetime] = {}  # provider -> live polls never look past this
        self._spare: dict[str, datetime] = {}  # media provider -> last poll that did without it
        self._gap_end: datetime | None = None  # end of the last gap that was caught up
        self._gap_loaded = False
        self._gap_ids: set[str] = set()  # new articles of this poll that belong to that gap
        self._failing: dict[str, str] = {}  # source -> error already logged

    # ------------------------------------------------------------ schedule
    def _is_due(self, name: str, now: datetime) -> bool:
        return now >= self._due.get(name, now)

    def _schedule(self, name: str, now: datetime) -> None:
        cadence = self.cadences.get(name)
        nxt = cadence.next_due(now, Session.REGULAR, self._rng) if cadence else None
        # news cadences do not depend on the session (quiet hours never stop polling)
        self._due[name] = nxt if nxt is not None else now + timedelta(minutes=30)

    def _retry_soon(self, name: str, now: datetime, err: Exception) -> None:
        """After a failure: its normal cadence or 60 s, whichever is sooner."""
        if isinstance(err, RateLimited) and err.retry_after:
            self._due[name] = now + min(timedelta(seconds=err.retry_after), MAX_RETRY_AFTER)
        else:
            self._due[name] = min(self._due.get(name, now + RETRY), now + RETRY)

    def next_due(self, now: datetime) -> datetime:
        names = [p.name for p in self.primaries] + [MEDIA] * bool(self.media_chain.providers)
        return min((self._due.get(n, now) for n in names), default=now)

    def _log_failed(self, event: str, source: str, error: str, **extra: Any) -> None:
        if self._failing.get(source) != error:  # state changes only
            self._failing[source] = error
            log.warning(event, provider=source, error=error, **extra)

    def _log_ok(self, source: str) -> None:
        if self._failing.pop(source, None) is not None:
            log.info("news.recovered", provider=source)

    # ------------------------------------------------------------ watermarks
    async def _since(self, name: str, now: datetime) -> tuple[datetime, bool]:
        """Where the next live poll of ``name`` starts, and whether it still owes the last gap."""
        if not self._gap_loaded:
            saved = await self.store.get_ingest_state(GAP_KEY)
            self._gap_end = saved.watermark if saved is not None else None
            self._gap_loaded = True
        st = await self.store.get_ingest_state(state_key(name))
        watermark = st.watermark if st is not None else None
        since = now - self.lookback if watermark is None else self.reach(name, watermark)
        since = max(since, now - MAX_FIRST_SIGHT_AGE)
        self._floors.setdefault(name, since)
        owes = self._gap_end is not None and (watermark is None or watermark < self._gap_end)
        return since, owes

    def reach(self, name: str, watermark: datetime) -> datetime:
        """How far back a fetch of ``name`` looks when its last good poll was at ``watermark``."""
        # the chain did fine without a spare provider, so its old watermark is no gap
        watermark = max(watermark, self._spare.get(name, watermark))
        floor = self._floors.get(name)
        if floor is None:  # nothing read since this start
            return watermark - RESTART_OVERLAPS.get(name, RESTART_OVERLAP)
        return max(watermark - self.overlap(name), floor)

    async def hold(self, name: str, until: datetime) -> None:
        """The catch-up gave up on a gap that ended at ``until``: it is retried apart, and live
        polls never look into it [O-87]."""
        self._floors[name] = until
        await self._set_gap_end(until)

    async def gap_done(self, until: datetime, read: Mapping[str, datetime]) -> None:
        """The gap up to ``until`` was caught up; ``read``: provider -> how far back it read."""
        self._floors.update(read)
        await self._set_gap_end(until)

    async def _set_gap_end(self, until: datetime) -> None:
        self._gap_end, self._gap_loaded = until, True
        await self.store.set_ingest_state(IngestState(key=GAP_KEY, watermark=until))

    def split_gap(self, articles: Sequence[Article]) -> tuple[list[Article], list[Article]]:
        """The new articles of the last poll as (from the last gap, live)."""
        ids, self._gap_ids = self._gap_ids, set()
        return [a for a in articles if a.id in ids], [a for a in articles if a.id not in ids]

    def _mark_gap(self, items: Sequence[NewsItem], owes: bool) -> list[NewsItem]:
        """Flag what was published before the last gap ended, by a source that missed it."""
        end = self._gap_end
        if end is None:
            return list(items)
        return [
            i.model_copy(
                update={"extra": {**i.extra, "gap": True}, "first_seen_at": i.published_at}
            )
            if i.published_at < end and (owes or i.extra.get("overdue"))
            else i
            for i in items
        ]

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
                last_error=mask_text(f"{type(exc).__name__}: {exc}")[:200],
            )
        )

    # ------------------------------------------------------------ polling
    async def _poll_primary(
        self, p: NewsProvider, tickers: Sequence[str], now: datetime
    ) -> list[NewsItem]:
        if not p.capabilities:  # disabled (e.g. EDGAR without SEC_USER_AGENT)
            return []
        await self._restore_cursor(p)
        since, owes = await self._since(p.name, now)
        limiter = self.limiters.get(p.name)
        items: list[NewsItem] = []
        try:
            async with limiter or nullcontext():
                items += await p.get_news(tickers, since, None)
            get_gap = getattr(p, "get_gap", None)
            if owes and get_gap is not None:
                items += await get_gap(tickers, since, None)
        except Exception as exc:
            err = classify_http(exc, now=now)
            self._log_failed("news.primary_failed", p.name, type(err).__name__)
            self._retry_soon(p.name, now, err)
            await self._failed(p.name, err)
            return self._mark_gap(items, owes)
        self._log_ok(p.name)
        await self._ok(p.name, now)
        return self._mark_gap(items, owes)

    async def _poll_media(self, tickers: Sequence[str], now: datetime) -> list[NewsItem]:
        polled: set[str] = set()

        async def op(p: NewsProvider) -> list[NewsItem]:
            if not self._is_due(p.name, now):
                return []  # healthy, but not due on its own cadence: keeps its slot
            polled.add(p.name)
            since, owes = await self._since(p.name, now)
            return self._mark_gap(await p.get_news(tickers, since, None), owes)

        try:
            results = await self.media_chain.fan_in(op, Capability.NEWS, n=self.fan_in)
        except (AllProvidersFailed, Offline) as exc:
            self._log_failed("news.media_failed", MEDIA, type(exc).__name__, detail=str(exc))
            results = []
        else:
            self._log_ok(MEDIA)
        for name, err in self.media_chain.last_results:
            if err is not None:
                await self._failed(name, err)
        out: list[NewsItem] = []
        for items, name in results:
            if name in polled:
                await self._ok(name, now)
                self._schedule(name, now)
                out.extend(items)
        self._schedule_media({name for _, name in results}, now)
        return out

    def _schedule_media(self, answered: set[str], now: datetime) -> None:
        """The chain is next needed when a provider holding a slot is due, or in 60 s when one
        ahead of them failed or was skipped. Providers below the last slot are spare: they are
        always due, so a failure above them is filled in the same cycle, but they never cause
        a poll themselves."""
        nxt: list[datetime] = []
        slots = self.fan_in
        for p in self.media_chain.providers:
            if slots == 0:
                self._spare[p.name] = now
            elif p.name in answered:
                slots -= 1
                nxt.append(self._due.get(p.name, now + RETRY))
            else:
                nxt.append(now + RETRY)
        self._due[MEDIA] = min(nxt, default=now + RETRY)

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
                self._schedule(p.name, now)  # a failure moves it closer
                items.extend(await self._poll_primary(p, tickers, now))
        if self.media_chain.providers and self._is_due(MEDIA, now):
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
        self._gap_ids = set()
        self.start_reject_load()
        now = self.clock.now()
        rejects, stored = self._load_future_rejects(now)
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
                if item.extra.get("gap"):
                    self._gap_ids.add(article.id)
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

    def start_reject_load(self) -> None:
        if isinstance(self.store, MongoStore):
            self.store.start_reject_load()

    def reject_snapshot(self) -> IngestState | None:
        now = self.clock.now()
        rejects, _ = self._load_future_rejects(now)
        if not rejects:
            return None
        return IngestState(
            key=FUTURE_REJECTS_KEY, last_success=now, watermark=now, cursor=dump_rejects(rejects)
        )

    def _load_future_rejects(
        self, now: datetime
    ) -> tuple[dict[str, datetime], dict[str, datetime]]:
        """Merge only memory. The first live batch never waits for storage."""
        stored: dict[str, datetime] = {}
        st = self.store.cached_rejects()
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
        self.start_reject_load()
        self.store.queue_rejects(state)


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
