"""Three-layer online clusterer, per ticker (ARCH 9.5) [O-17, O-19, O-22, O-23, O-31, D-11].

For each new relevant article, for each of its (primary) tickers, cheapest layer first:

| Layer | Rule                                                                              |
|-------|-----------------------------------------------------------------------------------|
| 2     | syndicated copy: word-shingle Jaccard >= 0.80 with a member of a story whose last |
|       | activity is within 72 h (closed stories too: late copies attach), no hard conflict |
| 3a    | singleton type: same ticker, same singleton EventType, story active, no hard       |
|       | conflict, same counterparty for MA_ACQUIRER                                        |
| 3b    | semantic (only when the embedder is semantic): candidates from                     |
|       | ``Store.similar(ticker, vec, since=now-72h)`` [O-22]; best story by max member     |
|       | cosine; centroid cosine >= t_low - 0.10 (anti-chaining); >= t_high joins, t_low to |
|       | t_high joins only when corroborated (same non-generic type or a shared salient     |
|       | token: counterparty, money amount, a capitalised name)                             |
| new   | new Story seeded by the article; ``follows`` = the older story it would have       |
|       | matched, when that story is past its window                                        |

(Layer 1, exact dedupe, runs in ``news.poller`` before this.)

Windows: a story accepts members while ``t - last_seen <= 24 h`` and ``t - first_seen <= 72 h``
where ``t`` is the article's ``published_at`` (already sanitised by P4), so replays and
backfills cluster by event time. Roundups (poller flag, >= 3 tickers, roundup phrases) go to a
per-day bucket: they never seed or join a story and never count as an outlet [O-23].

Story statistics come only from ``news.outlets.count_outlets()`` [O-23], measured from the
earliest ``seen_at`` among the members (the 30 min pickup window is about when we saw it).
Batches are processed in ``(published_at, id)`` order, so shuffled input gives identical
stories (D-14).
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np

from newsengine.classify.rules import (
    ABOUT_OTHER_FLAG,
    DENIAL_FLAG,
    DOUBT_FLAGS,
    OWN_FEED_FLAG,
    QUESTIONED_FLAG,
    RAISED_FLAG,
    RUMOUR_FLAG,
    UNSURE_FLAG,
    Classification,
    classify,
)
from newsengine.clock import Clock
from newsengine.cluster.embedder import Embedder, HashingEmbedder, embed_text
from newsengine.cluster.guards import Features, hard_conflict, is_roundup, money_match
from newsengine.cluster.shingles import copy_similarity
from newsengine.config import ClusteringSettings, EmbedderThresholds
from newsengine.logging import get_logger
from newsengine.models import (
    Article,
    SourceRef,
    Story,
    StoryStatus,
    ny_date,
    sha1_hex,
    url_key_for,
)
from newsengine.news.outlets import ROUNDUP_FLAG, corroboration, count_outlets, is_primary
from newsengine.store.base import Store
from newsengine.taxonomy import (
    GENERIC_TYPES,
    SINGLETON_TYPES,
    EventType,
    SourceKind,
    SourceTier,
    tier_for_outlet,
)

log = get_logger(__name__)

NEEDS_REVIEW_FLAG = "needs_review"
SECOND_TYPE_PREFIX = "second_type:"
LATE_COPY_FIELD = "late_copy"  # pseudo field in changed_fields: a copy joined a closed story
VECTOR_CACHE_MAX = 5000
LOAD_LIMIT = 100_000

_CAP_WORD = re.compile(r"(?=[\w&.'-]*[A-Z])[\w&.'-]{3,}")
_COMMON_CAPS = frozenset(
    {
        "the", "and", "for", "with", "after", "over", "into", "from", "says", "said", "say",
        "new", "its", "inc", "corp", "co", "ltd", "plc", "llc", "stock", "stocks", "shares",
        "update", "exclusive", "corrected", "breaking", "report", "reports", "wall", "street",
        "news", "this", "that", "will", "has", "have", "are", "was", "were", "amid", "as",
        "ceo", "cfo", "sources", "company", "deal", "billion", "million", "biggest",
    }
)  # fmt: skip


# (article, ticker, what the rules say) -> what counts
Refine = Callable[[Article, str, Classification], Classification]


@dataclass(frozen=True, slots=True)
class StoryUpdate:
    """One story touched by one ``ingest`` batch: the input to scoring (P6b)."""

    story: Story
    is_new: bool
    added_article_ids: tuple[str, ...]
    changed_fields: frozenset[str]


@dataclass
class _Live:
    story: Story
    vec_sum: np.ndarray | None = None
    salient: set[str] = field(default_factory=set)


@dataclass
class _Touched:
    is_new: bool
    before: dict[str, Any] | None
    added: list[str] = field(default_factory=list)
    late_copy: bool = False


def _story_id(ticker: str, seed_id: str) -> str:
    return "st_" + sha1_hex(f"{ticker}|{seed_id}")[:20]


def _cos(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(a @ b) / (na * nb)


class Clusterer:
    """Online per-ticker clusterer. One instance per engine; not thread safe (one loop)."""

    def __init__(
        self,
        store: Store,
        embedder: Embedder,
        cfg: ClusteringSettings,
        clock: Clock,
        *,
        aliases: Mapping[str, Sequence[str]] | None = None,
        executives: Mapping[str, Sequence[str]] | None = None,
        refine: Refine | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.cfg = cfg
        self.clock = clock
        self.aliases = {k.upper(): list(v) for k, v in (aliases or {}).items()}
        self.executives = {k.upper(): list(v) for k, v in (executives or {}).items()}
        self.refine = refine  # the second opinion, when it is on [O-96]
        self._stories: dict[str, _Live] = {}
        self._by_ticker: dict[str, list[str]] = {}
        self._articles: dict[str, Article] = {}
        self._features: dict[str, Features] = {}
        # (article id, ticker) -> what the article says about that ticker
        self._class: dict[tuple[str, str], Classification] = {}
        self._vectors: dict[str, np.ndarray] = {}
        self._vec_cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._roundups: dict[date, list[str]] = {}
        log.info(
            "cluster.mode",
            embedder=embedder.name,
            mode="semantic" if embedder.semantic else "lexical",
        )

    # ------------------------------------------------------------ config helpers
    @property
    def idle(self) -> timedelta:
        return timedelta(hours=self.cfg.idle_window_h)

    @property
    def lifespan(self) -> timedelta:
        return timedelta(hours=self.cfg.max_window_h)

    @property
    def thresholds(self) -> EmbedderThresholds:
        return self.cfg.thresholds.get(self.embedder.name) or EmbedderThresholds()

    def roundup_bucket(self, day: date) -> list[str]:
        """Article ids routed to the roundup bucket for one New York day."""
        return list(self._roundups.get(day, []))

    def article_for_url(self, url: str) -> Article | None:
        """Read-only access to the already loaded headline and snippet for a digest link."""
        return self._articles.get(url_key_for(url))

    def stories(self, ticker: str | None = None) -> list[Story]:
        """Stories held in memory (copies), oldest first."""
        out = [lv.story for lv in self._stories.values()]
        if ticker is not None:
            out = [s for s in out if s.ticker == ticker]
        return [s.model_copy(deep=True) for s in sorted(out, key=lambda s: (s.first_seen, s.id))]

    # ------------------------------------------------------------ public API
    async def ingest(self, articles: Iterable[Article]) -> list[StoryUpdate]:
        """Cluster one batch of new relevant articles; persist articles and stories."""
        now = self.clock.now()
        unique = {a.id: a.model_copy(deep=True) for a in articles}
        batch = sorted(unique.values(), key=lambda a: (a.published_at, a.id))
        touched: dict[str, _Touched] = {}
        fresh: list[Article] = []
        for a in batch:
            self._classify(a)
            if is_roundup(a):
                await self._to_roundup(a)
            elif a.id in self._articles and self._articles[a.id].story_ids:
                self._update_member(a, touched)
                await self.store.upsert_article(self._articles[a.id])
            else:
                fresh.append(a)
        vectors = await self._encode(fresh)
        for a in fresh:
            vec = vectors.get(a.id)
            if vec is not None:
                a.embedding = [float(x) for x in vec]
                a.embedder = self.embedder.name
                self._vectors[a.id] = vec
            self._articles[a.id] = a
            self._features[a.id] = Features.of_article(a)
            for ticker in sorted(dict.fromkeys(t.upper() for t in a.tickers)):
                await self._assign(a, ticker, now, touched)
            await self.store.upsert_article(a)
        return await self._finish(touched)

    async def attach(self, story_id: str, articles: Iterable[Article]) -> list[StoryUpdate]:
        """Add enrichment articles (P6b, ARCH 10.4) to a known story as members, skipping
        the matching layers, but only those that classify to the story's own event type: a
        search for "Nvidia forecast" also finds unrelated Nvidia news, which must neither
        confirm the story nor become its reason [O-86]. The merge guards stay out of it.
        Outlet stats are rebuilt through ``count_outlets()`` as for any member [O-23].
        Articles already known are ignored. Returns the story update (empty if unknown)."""
        lv = self._stories.get(story_id)
        if lv is None:
            return []
        touched: dict[str, _Touched] = {}
        for a in sorted(articles, key=lambda x: (x.published_at, x.id)):
            if a.id in self._articles:
                continue
            a = a.model_copy(deep=True)
            self._classify(a)
            if self._type(a.id, lv.story.ticker) is not lv.story.event_type or self._separate(
                a, lv.story
            ):
                log.debug("cluster.lookup_other_event", story=story_id, headline=a.title)
                for key in [k for k in self._class if k[0] == a.id]:
                    del self._class[key]
                continue
            self._articles[a.id] = a
            self._features[a.id] = Features.of_article(a)
            self._join(lv, a, touched, layer="enrich")
            await self.store.upsert_article(a)
        return await self._finish(touched)

    def members(self, story_id: str) -> list[Article]:
        """The loaded articles of a story, its headline first."""
        lv = self._stories.get(story_id)
        if lv is None:
            return []
        found = [self._articles[i] for i in lv.story.article_ids if i in self._articles]
        return sorted(found, key=lambda m: self._headline_rank(m, lv.story))

    async def reconsider(self, story_id: str) -> list[StoryUpdate]:
        """A second opinion on the story has arrived [O-96]: take the better type, then join
        the live story about the same event, so that two newsrooms can confirm each other."""
        lv = self._stories.get(story_id)
        if lv is None or lv.story.status is not StoryStatus.OPEN:
            return []
        s, members, touched = lv.story, self.members(story_id), dict[str, _Touched]()
        self._touch(lv, touched)
        for a in members:
            self._classify(a)
        raised = [a for a in members if self._class[(a.id, s.ticker)].raised]
        if raised:
            others = [o for o in self._ticker_stories(s.ticker) if o is not lv]
            target = self._type_match(raised[0], s.ticker, others)
            if target is not None:
                for a in members:
                    self._join(target, a, touched, layer="second_opinion")
                    await self.store.upsert_article(a)
                # empty, so that no later copy finds this story instead
                s.status, s.article_ids = StoryStatus.CLOSED, []
            else:
                s.event_type = self._type(raised[0].id, s.ticker) or s.event_type
        self._rebuild(lv)
        return [u for u in await self._finish(touched) if u.changed_fields]

    async def set_first_seen_price(self, story_id: str, price: float | None) -> Story | None:
        """Set ``first_seen_price`` on a live story (the engine resolves it from the price
        history, O-35) and persist it. Returns a copy of the story, or None if unknown."""
        lv = self._stories.get(story_id)
        if lv is None:
            return None
        if lv.story.first_seen_price != price:
            lv.story.first_seen_price = price
            await self.store.upsert_story(lv.story)
        return lv.story.model_copy(deep=True)

    async def load_active(self, now: datetime, *, source: Store | None = None) -> int:
        """Rebuild in-memory state from the store after a restart. Returns stories loaded."""
        since = now - timedelta(hours=self.cfg.follows_lookback_h)
        source = source if source is not None else self.store
        stories = await source.stories(since, limit=LOAD_LIMIT)
        wanted: dict[str, set[str]] = {}
        first: dict[str, datetime] = {}
        for s in sorted(stories, key=lambda s: (s.first_seen, s.id)):
            if s.id in self._stories:
                continue
            self._stories[s.id] = _Live(story=s)
            self._by_ticker.setdefault(s.ticker, []).append(s.id)
            wanted.setdefault(s.ticker, set()).update(s.article_ids)
            first[s.ticker] = min(first.get(s.ticker, s.first_seen), s.first_seen)
        for ticker, ids in sorted(wanted.items()):
            for a in await source.recent_articles(ticker, first[ticker]):
                if a.id in ids and a.id not in self._articles:
                    self._classify(a)
                    self._articles[a.id] = a
                    self._features[a.id] = Features.of_article(a)
                    if a.embedding:
                        self._vectors[a.id] = np.asarray(a.embedding, dtype=np.float64)
        for lv in self._stories.values():
            self._rebuild(lv)
        log.info("cluster.loaded", stories=len(stories), articles=len(self._articles))
        return len(stories)

    async def sweep(self, now: datetime) -> list[Story]:
        """Close stories past their window and evict long-dead ones from memory.
        Returns the stories closed by this call (already persisted)."""
        closed: list[Story] = []
        for sid in sorted(self._stories):
            s = self._stories[sid].story
            if s.status is StoryStatus.OPEN and (
                now - s.last_seen > self.idle or now - s.first_seen > self.lifespan
            ):
                s.status = StoryStatus.CLOSED
                await self.store.upsert_story(s)
                closed.append(s.model_copy(deep=True))
        horizon = now - timedelta(hours=self.cfg.follows_lookback_h)
        dead = [sid for sid, lv in self._stories.items() if lv.story.last_seen < horizon]
        for sid in dead:
            lv = self._stories.pop(sid)
            self._by_ticker[lv.story.ticker].remove(sid)
        if dead:
            keep = {i for lv in self._stories.values() for i in lv.story.article_ids}
            for aid in [i for i in self._articles if i not in keep]:
                self._articles.pop(aid, None)
                self._features.pop(aid, None)
                for key in [k for k in self._class if k[0] == aid]:
                    del self._class[key]
                self._vectors.pop(aid, None)
        for day in [d for d in self._roundups if d < ny_date(horizon)]:
            del self._roundups[day]
        return closed

    # ------------------------------------------------------------ batch steps
    def _type(self, aid: str, ticker: str) -> EventType | None:
        """Event type of one article for one ticker's story."""
        c = self._class.get((aid, ticker))
        if c is not None:
            return c.event_type
        a = self._articles.get(aid)
        return a.event_type if a is not None else None

    def _doubts(self, aid: str, ticker: str) -> frozenset[str]:
        """``denial``, ``about_other`` and ``unsure``, for one ticker [O-83]."""
        c = self._class.get((aid, ticker))
        return frozenset(c.doubts) if c is not None else frozenset()

    def _separate(self, a: Article, s: Story) -> bool:
        """Same type, but not the same event [O-83]:

        - another company's guidance never confirms the watched company's own (who is bought
          in a takeover is left to the counterparty guard, as before);
        - a report published after the denial is new information, so it starts a new story. A
          denial itself does join the story it denies."""
        mine = self._doubts(a.id, s.ticker)
        if s.event_type is not EventType.TAKEOVER_TARGET and (ABOUT_OTHER_FLAG in mine) != (
            ABOUT_OTHER_FLAG in s.flags
        ):
            return True
        if DENIAL_FLAG in mine or DENIAL_FLAG not in s.flags:
            return False
        denied_at = max(
            (
                m.published_at
                for m in (self._articles.get(i) for i in s.article_ids)
                if m is not None and DENIAL_FLAG in self._doubts(m.id, s.ticker)
            ),
            default=None,
        )
        return denied_at is not None and a.published_at > denied_at

    def _feat(self, aid: str, ticker: str) -> Features | None:
        base = self._features.get(aid)
        if base is None:
            return None
        return dataclasses.replace(base, event_type=self._type(aid, ticker))

    def _classify(self, a: Article) -> None:
        """Type per ticker, with that ticker's aliases, so "Microsoft to acquire Nvidia" is
        MA_ACQUIRER for MSFT and TAKEOVER_TARGET for NVDA [review #17]. The article-level
        ``event_type`` is the one for its first ticker."""
        tickers = list(dict.fromkeys(t.upper() for t in a.tickers))
        per = {
            t: classify(
                a,
                # a symbol alone cannot tell whose news it is: then the wording decides
                aliases=[t, *self.aliases[t]] if self.aliases.get(t) else [],
                executives=self.executives.get(t, []),
            )
            for t in tickers
        }
        if self.refine is not None:
            per = {t: self.refine(a, t, ct) for t, ct in per.items()}
        for t, ct in per.items():
            self._class[(a.id, t)] = ct
        if a.event_type is not None and a.source_kind is not SourceKind.FILING:
            return
        c = per[tickers[0]] if tickers else classify(a)
        a.event_type = c.event_type
        a.type_confidence = c.confidence
        flags = [
            f
            for f in a.flags
            if not f.startswith(SECOND_TYPE_PREFIX) and f != RUMOUR_FLAG and f not in DOUBT_FLAGS
        ]
        if c.rumour:
            flags.append(RUMOUR_FLAG)
        flags += c.doubts
        if c.second_type is not None:
            flags.append(SECOND_TYPE_PREFIX + c.second_type.value)
        a.flags = flags

    async def _to_roundup(self, a: Article) -> None:
        if ROUNDUP_FLAG not in a.flags:
            a.flags = [*a.flags, ROUNDUP_FLAG]
        bucket = self._roundups.setdefault(ny_date(a.published_at), [])
        if a.id not in bucket:
            bucket.append(a.id)
        await self.store.upsert_article(a)

    async def _encode(self, fresh: Sequence[Article]) -> dict[str, np.ndarray]:
        if not fresh or not self.embedder.semantic:
            return {}
        texts = {
            a.id: embed_text(a.title_norm, a.snippet, self.cfg.embed_snippet_chars) for a in fresh
        }
        keys = {aid: sha1_hex(t) for aid, t in texts.items()}
        todo = sorted(
            {keys[aid]: t for aid, t in texts.items() if keys[aid] not in self._vec_cache}.items()
        )
        if todo:
            try:
                mat = await asyncio.to_thread(self.embedder.encode, [t for _, t in todo])
            except Exception as exc:  # D-02: a broken model degrades to lexical mode
                log.warning(
                    "cluster.embedder_failed",
                    embedder=self.embedder.name,
                    error=f"{type(exc).__name__}: {exc}"[:200],
                    mode="lexical",
                )
                self.embedder = HashingEmbedder()
                return {}
            for (key, _), row in zip(todo, mat, strict=True):
                self._vec_cache[key] = np.asarray(row, dtype=np.float64)
                if len(self._vec_cache) > VECTOR_CACHE_MAX:
                    self._vec_cache.popitem(last=False)
        return {aid: self._vec_cache[keys[aid]] for aid in texts if keys[aid] in self._vec_cache}

    # ------------------------------------------------------------ assignment
    def _window_ok(self, s: Story, t: datetime) -> bool:
        """Two-sided [review #17]: not more than 24 h after the last member nor before the
        first, and the story (with ``t``) still spans no more than 72 h."""
        return (
            s.status is StoryStatus.OPEN
            and t - s.last_seen <= self.idle
            and s.first_seen - t <= self.idle
            and max(s.last_seen, t) - min(s.first_seen, t) <= self.lifespan
        )

    def _ticker_stories(self, ticker: str) -> list[_Live]:
        return [self._stories[sid] for sid in self._by_ticker.get(ticker, [])]

    def _story_conflict(self, fa: Features, s: Story) -> str | None:
        for aid in dict.fromkeys((s.seed_article_id, s.headline_article_id)):
            fb = self._feat(aid, s.ticker)
            if fb is None:
                continue
            reason = hard_conflict(fa, fb, self.cfg.money_tolerance)
            if reason is not None:
                return reason
        return None

    def _copy_match(
        self, a: Article, ticker: str, stories: Sequence[_Live]
    ) -> tuple[_Live, Article] | None:
        t = a.published_at
        lookback = timedelta(hours=self.cfg.late_copy_lookback_h)
        fa = self._feat(a.id, ticker)
        assert fa is not None
        best: tuple[float, int, _Live, Article] | None = None
        for rank, lv in enumerate(stories):
            s = lv.story
            # late copies: only a bounded lookback after the story's last activity, never
            # long before it [review #17]
            if not self._window_ok(s, t) and not (
                timedelta(0) <= t - s.last_seen <= lookback
                or timedelta(0) <= s.first_seen - t <= self.idle
            ):
                continue
            for mid in s.article_ids:
                m = self._articles.get(mid)
                if m is None or m.id == a.id:
                    continue
                # a copy is published close to its original: the same headline a day later
                # ("stock rises 3% in premarket") is a new event, not a copy
                if abs(t - m.published_at) > self.idle:
                    continue
                sim = copy_similarity(
                    a.title_norm, a.snippet, m.title_norm, m.snippet, self.cfg.shingle_n
                )
                if sim < self.cfg.syndicated_jaccard:
                    continue
                fm = self._feat(m.id, ticker)
                if fm is None or hard_conflict(fa, fm, self.cfg.money_tolerance) is not None:
                    continue
                if self._separate(a, s):
                    continue
                if best is None or (sim, -rank) > (best[0], -best[1]):
                    best = (sim, rank, lv, m)
        return (best[2], best[3]) if best is not None else None

    def _type_match(self, a: Article, ticker: str, stories: Sequence[_Live]) -> _Live | None:
        et = self._type(a.id, ticker)
        if et not in SINGLETON_TYPES:
            return None
        fa = self._feat(a.id, ticker)
        assert fa is not None
        active = [lv for lv in stories if self._window_ok(lv.story, a.published_at)]
        for lv in sorted(active, key=lambda lv: (lv.story.last_seen, lv.story.id), reverse=True):
            s = lv.story
            if s.event_type is not et or self._story_conflict(fa, s) is not None:
                continue
            if self._separate(a, s):
                continue
            if et is EventType.MA_ACQUIRER:
                seed = self._feat(s.seed_article_id, ticker)
                if not (fa.counterparty and seed and seed.counterparty == fa.counterparty):
                    continue
            return lv
        return None

    def _corroborated(self, a: Article, lv: _Live) -> bool:
        s = lv.story
        et = self._type(a.id, s.ticker)
        if et is not None and et not in GENERIC_TYPES and et is s.event_type:
            return True
        fa = self._feat(a.id, s.ticker)
        for mid in (s.seed_article_id, s.headline_article_id):
            fm = self._feat(mid, s.ticker)
            if fa is None or fm is None:
                continue
            if fa.counterparty and fa.counterparty == fm.counterparty:
                return True
            if any(money_match(x, y, self.cfg.money_tolerance) for x in fa.money for y in fm.money):
                return True
        return bool(self._salient(a, s.ticker) & lv.salient)

    def _salient(self, a: Article, ticker: str) -> set[str]:
        skip = {ticker.lower(), *(x.lower() for x in self.aliases.get(ticker, []))}
        words = {re.sub(r"'s$", "", w.lower()).strip(".") for w in _CAP_WORD.findall(a.title)}
        return {w for w in words if w and w not in _COMMON_CAPS and w not in skip}

    async def _semantic_match(
        self, a: Article, ticker: str, now: datetime, stories: Sequence[_Live]
    ) -> _Live | None:
        vec = self._vectors.get(a.id)
        if not self.embedder.semantic or vec is None or not np.any(vec):
            return None
        try:
            hits = await self.store.similar(
                ticker, vec.tolist(), now - self.lifespan, self.cfg.similar_k
            )
        except ValueError as exc:  # e.g. vectors stored by another embedder (dims differ)
            log.warning("cluster.similar_failed", ticker=ticker, error=str(exc)[:200])
            return None
        active = {lv.story.id: lv for lv in stories if self._window_ok(lv.story, a.published_at)}
        best: dict[str, float] = {}
        for art, score in hits:
            sid = art.story_ids.get(ticker)
            if sid in active and score > best.get(sid, -2.0):
                best[sid] = score
        if not best:
            return None
        sid, score = max(best.items(), key=lambda kv: (kv[1], kv[0]))
        lv = active[sid]
        th = self.thresholds
        fa = self._feat(a.id, ticker)
        if fa is None or self._story_conflict(fa, lv.story) is not None:
            return None
        if self._separate(a, lv.story):
            return None
        if lv.vec_sum is None or _cos(vec, lv.vec_sum) < th.t_low - self.cfg.centroid_margin:
            return None  # anti-chaining
        if score >= th.t_high or (score >= th.t_low and self._corroborated(a, lv)):
            return lv
        return None

    def _follows(self, a: Article, ticker: str, stories: Sequence[_Live]) -> str | None:
        """The most recent older story ``a`` would have matched, now past its window."""
        t = a.published_at
        horizon = timedelta(hours=self.cfg.follows_lookback_h)
        fa = self._feat(a.id, ticker)
        assert fa is not None
        et = self._type(a.id, ticker)
        vec = self._vectors.get(a.id)
        older = [
            lv
            for lv in stories
            if not self._window_ok(lv.story, t)
            and timedelta(0) <= t - lv.story.last_seen <= horizon
        ]
        for lv in sorted(older, key=lambda lv: (lv.story.last_seen, lv.story.id), reverse=True):
            s = lv.story
            if self._story_conflict(fa, s) is not None:
                continue
            if et in SINGLETON_TYPES and et is s.event_type:
                return s.id
            for mid in s.article_ids:
                m = self._articles.get(mid)
                if m is not None and (
                    copy_similarity(
                        a.title_norm, a.snippet, m.title_norm, m.snippet, self.cfg.shingle_n
                    )
                    >= self.cfg.syndicated_jaccard
                ):
                    return s.id
            if (
                vec is not None
                and lv.vec_sum is not None
                and _cos(vec, lv.vec_sum) >= self.thresholds.t_high
            ):
                return s.id
        return None

    async def _assign(
        self, a: Article, ticker: str, now: datetime, touched: dict[str, _Touched]
    ) -> None:
        stories = self._ticker_stories(ticker)
        copy = self._copy_match(a, ticker, stories)
        if copy is not None:
            lv, original = copy
            if a.syndicated_of is None:
                a.syndicated_of = original.syndicated_of or original.id
            self._join(lv, a, touched, layer="copy")
            return
        lv_t = self._type_match(a, ticker, stories)
        if lv_t is not None:
            self._join(lv_t, a, touched, layer="type")
            return
        lv_s = await self._semantic_match(a, ticker, now, stories)
        if lv_s is not None:
            self._join(lv_s, a, touched, layer="semantic")
            return
        self._new_story(a, ticker, stories, touched)

    # ------------------------------------------------------------ story mutation
    def _source(self, a: Article) -> SourceRef:
        return SourceRef(url=a.canonical_url, headline=a.title, outlet=a.outlet_id)

    def _touch(self, lv: _Live, touched: dict[str, _Touched]) -> _Touched:
        sid = lv.story.id
        if sid not in touched:
            touched[sid] = _Touched(is_new=False, before=lv.story.model_dump())
        return touched[sid]

    def _new_story(
        self, a: Article, ticker: str, stories: Sequence[_Live], touched: dict[str, _Touched]
    ) -> None:
        sid = _story_id(ticker, a.id)
        t = a.published_at
        s = Story(
            id=sid,
            ticker=ticker,
            event_type=self._type(a.id, ticker) or EventType.OTHER,
            first_seen=t,
            last_seen=t,
            seed_article_id=a.id,
            headline_article_id=a.id,
            headline=a.title,
            one_line=a.one_line,
            article_ids=[a.id],
            sources=[self._source(a)],
            corrected="correction" in a.flags,
            follows=self._follows(a, ticker, stories),
        )
        lv = _Live(story=s)
        self._stories[sid] = lv
        self._by_ticker.setdefault(ticker, []).append(sid)
        a.story_ids = {**a.story_ids, ticker: sid}
        self._rebuild(lv)
        touched[sid] = _Touched(is_new=True, before=None, added=[a.id])
        log.debug("cluster.new_story", ticker=ticker, story=sid, follows=s.follows)

    def _join(self, lv: _Live, a: Article, touched: dict[str, _Touched], layer: str) -> None:
        tc = self._touch(lv, touched)
        s = lv.story
        if self._window_ok(s, a.published_at):
            # only an in-window member moves the window; a late copy never extends it
            s.first_seen = min(s.first_seen, a.published_at)
            s.last_seen = max(s.last_seen, a.published_at)
        else:
            tc.late_copy = True
        s.article_ids = [*s.article_ids, a.id]
        s.sources = [*s.sources, self._source(a)]
        if "correction" in a.flags:
            s.corrected = True
        et = self._type(a.id, s.ticker)
        if s.event_type in GENERIC_TYPES and et is not None and et not in GENERIC_TYPES:
            s.event_type = et
        a.story_ids = {**a.story_ids, s.ticker: s.id}
        tc.added.append(a.id)
        self._rebuild(lv)
        log.debug("cluster.join", ticker=s.ticker, story=s.id, layer=layer, article=a.id)

    def _update_member(self, a: Article, touched: dict[str, _Touched]) -> None:
        """A re-seen article keeps its story; a changed version is re-checked [research 04 s7]."""
        old = self._articles[a.id]
        a.story_ids = dict(old.story_ids)
        a.syndicated_of = old.syndicated_of
        a.embedding, a.embedder = old.embedding, old.embedder
        changed = a.content_hash != old.content_hash or a.title != old.title
        self._articles[a.id] = a
        self._features[a.id] = Features.of_article(a)
        for ticker, sid in sorted(a.story_ids.items()):
            lv = self._stories.get(sid)
            if lv is None:
                continue
            s = lv.story
            conflict = None
            fa = self._feat(a.id, ticker)
            if fa is not None and a.id not in (s.seed_article_id, s.headline_article_id):
                conflict = self._story_conflict(fa, s)
            if conflict is not None and NEEDS_REVIEW_FLAG not in a.flags:
                a.flags = [*a.flags, NEEDS_REVIEW_FLAG]
                log.warning(
                    "cluster.needs_review", ticker=ticker, story=sid, article=a.id, guard=conflict
                )
            if changed or "correction" in a.flags:
                self._touch(lv, touched)
                if "correction" in a.flags:
                    s.corrected = True
                s.sources = [self._source(a) if r.url == a.canonical_url else r for r in s.sources]
                self._rebuild(lv)

    def _rebuild(self, lv: _Live) -> None:
        """Recompute centroid, salient tokens, headline and outlet stats for one story."""
        s = lv.story
        members = [self._articles[i] for i in s.article_ids if i in self._articles]
        vecs = [self._vectors[m.id] for m in members if m.id in self._vectors]
        if vecs:
            lv.vec_sum = np.sum(np.stack(vecs), axis=0)
            norm = float(np.linalg.norm(lv.vec_sum))
            s.centroid = [float(x) for x in (lv.vec_sum / norm if norm else lv.vec_sum)]
        lv.salient = set()
        for m in members:
            lv.salient |= self._salient(m, s.ticker)
        if not members:
            return
        head = min(members, key=lambda m: self._headline_rank(m, s))
        s.headline_article_id, s.headline, s.one_line = head.id, head.title, head.one_line
        count = count_outlets(members, min(m.seen_at for m in members))
        s.outlets = sorted(count.outlets)
        s.weighted_outlets_30m = count.weighted
        s.tier1_outlets_30m = count.tier1_in_window
        s.has_primary_source = count.has_primary_source
        s.corroboration = corroboration(count)
        same = [
            c
            for m in members
            if (c := self._confidence(m, s.ticker)) is not None
            and self._type(m.id, s.ticker) is s.event_type
        ]
        s.confidence = max(same) if same else None
        s.flags = self._story_doubts(s, members)
        if RAISED_FLAG in s.flags and OWN_FEED_FLAG not in s.flags and count.tier1_total < 2:
            # a press-release wire does not confirm a type that only Claude gave [O-96]
            s.corroboration = corroboration(dataclasses.replace(count, has_primary_source=False))

    def _confidence(self, a: Article, ticker: str) -> float | None:
        c = self._class.get((a.id, ticker))
        return c.confidence if c is not None and c.raised else a.type_confidence

    def _story_doubts(self, s: Story, members: Sequence[Article]) -> list[str]:
        """What the articles of the story's own type leave in doubt. One denial is enough;
        "about another company" and "unsure" need all of them."""
        own = [
            self._doubts(m.id, s.ticker)
            for m in members
            if self._type(m.id, s.ticker) is s.event_type
        ]
        out = []
        if any(DENIAL_FLAG in d for d in own):
            out.append(DENIAL_FLAG)
        if own and all(ABOUT_OTHER_FLAG in d for d in own):
            out.append(ABOUT_OTHER_FLAG)
        elif own and all(d & {ABOUT_OTHER_FLAG, UNSURE_FLAG} for d in own):
            out.append(UNSURE_FLAG)
        if self.refine is not None:
            judged = [
                self._class.get((m.id, s.ticker))
                for m in members
                if self._type(m.id, s.ticker) is s.event_type
            ]
            if judged and all(c is not None and c.raised for c in judged):
                out.append(RAISED_FLAG)
                if any(c is not None and c.own_feed for c in judged):
                    out.append(OWN_FEED_FLAG)
            if judged and all(c is not None and c.questioned for c in judged):
                out.append(QUESTIONED_FLAG)
        return out

    def _headline_rank(self, m: Article, s: Story) -> tuple[int, int, int, datetime, str]:
        """Company source or tier-1 newsroom first, then earliest; never a syndicated copy, and
        not one that only mentions the event while another reports it."""
        tier = tier_for_outlet(m.outlet_id)
        best = is_primary(m) or tier is SourceTier.MAJOR
        vague = UNSURE_FLAG in self._doubts(m.id, s.ticker)
        return (1 if m.syndicated_of else 0, int(vague), 0 if best else 1, m.published_at, m.id)

    async def _finish(self, touched: dict[str, _Touched]) -> list[StoryUpdate]:
        out: list[StoryUpdate] = []
        for sid, tc in touched.items():
            s = self._stories[sid].story
            await self.store.upsert_story(s)
            after = s.model_dump()
            if tc.before is None:
                changed = frozenset(after)
            else:
                changed = frozenset(k for k, v in after.items() if tc.before.get(k) != v)
                if tc.late_copy:
                    changed |= {LATE_COPY_FIELD}
            out.append(
                StoryUpdate(
                    story=s.model_copy(deep=True),
                    is_new=tc.is_new,
                    added_article_ids=tuple(tc.added),
                    changed_fields=changed,
                )
            )
        return out
