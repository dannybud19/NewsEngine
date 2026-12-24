"""InMemoryStore: the default store for tests, offline runs and the build box [O-12, D-23].

Dicts and lists, numpy cosine for ``similar()`` [O-22], ``expire(now)`` emulating Mongo TTL
indexes, and a generic ``compact()`` that behaves like ``$unset`` + ``$set: {tier}``.
Everything handed in or out is deep-copied, like a real database round trip.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from pydantic import BaseModel

from newsengine.models import (
    Alert,
    Article,
    Digest,
    IngestState,
    LatestPrice,
    PriceBar,
    PriceTick,
    Story,
    StoryStatus,
    Tier,
    check_provider_key,
)
from newsengine.store.base import (
    AGE_FIELD,
    FOREVER_FIELDS,
    TICK_TTL_DAYS,
    TIER_FIELD,
    AlertKeyConflict,
)
from newsengine.store.ingest import FUTURE_REJECTS_KEY
from newsengine.store.vectors import rank_by_cosine

MEMBER_JOINED = "member joined "  # trace line of a market-wide alert (scoring.gates)


def _copy[M: BaseModel](m: M) -> M:
    return m.model_copy(deep=True)


class InMemoryStore:
    def __init__(self) -> None:
        self._ticks: dict[str, list[PriceTick]] = {}
        self._bars: dict[str, PriceBar] = {}
        self._latest: dict[str, LatestPrice] = {}
        self._articles: dict[str, Article] = {}
        self._by_provider_id: dict[str, str] = {}
        self._by_title_key: dict[str, str] = {}
        self._stories: dict[str, Story] = {}
        self._alerts: dict[str, Alert] = {}
        self._alert_keys: dict[str, str] = {}  # dedupe_key -> alert id
        # dedupe keys of alerts evicted from a hot window: still refused (a story key has no
        # day, so an open story older than the window must not alert again)
        self._retired_keys: dict[str, str] = {}
        self._digests: dict[str, Digest] = {}
        self._ingest: dict[str, IngestState] = {}
        self._open = False

    # ------------------------------------------------------------ lifecycle
    async def init(self) -> None:
        self._open = True

    async def close(self) -> None:
        self._open = False

    async def ping(self) -> bool:
        return True

    # ------------------------------------------------------------ prices
    async def add_ticks(self, ticks: Sequence[PriceTick]) -> None:
        touched: set[str] = set()
        seen: dict[str, set[tuple[datetime, str]]] = {}
        for t in ticks:
            rows = self._ticks.setdefault(t.symbol, [])
            if t.symbol not in seen and (
                not rows or (t.ts, t.source) > (rows[-1].ts, rows[-1].source)
            ):
                rows.append(t)  # a live tick is the newest: no need to look at the others
                continue
            keys = seen.get(t.symbol)
            if keys is None:
                keys = seen[t.symbol] = {(r.ts, r.source) for r in rows}
            if (t.ts, t.source) in keys:
                continue  # the same observation again (an outbox replay): idempotent
            keys.add((t.ts, t.source))
            rows.append(t)
            touched.add(t.symbol)
        for sym in touched:
            self._ticks[sym].sort(key=lambda t: (t.ts, t.source))

    async def ticks(self, symbol: str, start: datetime, end: datetime) -> list[PriceTick]:
        return [t for t in self._ticks.get(symbol, []) if start <= t.ts <= end]

    async def upsert_bars(self, bars: Sequence[PriceBar]) -> None:
        for b in bars:
            self._bars[b.bar_id] = b

    async def bars(self, symbol: str, res: str, start: datetime, end: datetime) -> list[PriceBar]:
        found = [
            b
            for b in self._bars.values()
            if b.symbol == symbol and b.res.value == res and start <= b.t <= end
        ]
        return sorted(found, key=lambda b: b.t)

    async def set_latest(self, p: LatestPrice) -> None:
        self._latest[p.symbol] = p

    async def latest(self, symbol: str) -> LatestPrice | None:
        return self._latest.get(symbol)

    async def all_latest(self) -> list[LatestPrice]:
        return [self._latest[s] for s in sorted(self._latest)]

    # ------------------------------------------------------------ news
    async def find_exact(
        self, provider_id: str | None, url_key: str, title_key: str
    ) -> Article | None:
        art_id: str | None = None
        if provider_id is not None:
            check_provider_key(provider_id)
            art_id = self._by_provider_id.get(provider_id)
        if art_id is None and url_key in self._articles:
            art_id = url_key
        if art_id is None:
            art_id = self._by_title_key.get(title_key)
        return _copy(self._articles[art_id]) if art_id is not None else None

    async def upsert_article(self, a: Article) -> bool:
        is_new = a.id not in self._articles
        self._put_article(_copy(a))
        return is_new

    def _put_article(self, stored: Article) -> None:
        old = self._articles.get(stored.id)
        if old is not None:
            self._unindex_article(old)
        self._articles[stored.id] = stored
        for pid in stored.provider_ids:
            self._by_provider_id[pid] = stored.id
        self._by_title_key[stored.title_key] = stored.id

    def _unindex_article(self, a: Article) -> None:
        for pid in a.provider_ids:
            if self._by_provider_id.get(pid) == a.id:
                del self._by_provider_id[pid]
        if self._by_title_key.get(a.title_key) == a.id:
            del self._by_title_key[a.title_key]

    def _ticker_articles(self, ticker: str, since: datetime) -> list[Article]:
        return [
            a for a in self._articles.values() if ticker in a.tickers and a.published_at >= since
        ]

    async def recent_articles(self, ticker: str, since: datetime) -> list[Article]:
        found = sorted(self._ticker_articles(ticker, since), key=lambda a: (a.published_at, a.id))
        return [_copy(a) for a in found]

    async def similar(
        self, ticker: str, vector: Sequence[float], since: datetime, k: int = 10
    ) -> list[tuple[Article, float]]:
        """Cosine similarity over embeddings of ``ticker`` articles since ``since`` [O-22].
        Sorted by score desc, then id for determinism. Zero vectors never match."""
        if k <= 0:
            return []
        ranked = rank_by_cosine(self._ticker_articles(ticker, since), vector, k)
        return [(_copy(a), s) for a, s in ranked]

    async def upsert_story(self, s: Story) -> None:
        self._stories[s.id] = _copy(s)

    async def get_story(self, story_id: str) -> Story | None:
        s = self._stories.get(story_id)
        return _copy(s) if s is not None else None

    async def active_stories(self, ticker: str, since: datetime) -> list[Story]:
        found = [
            s
            for s in self._stories.values()
            if s.ticker == ticker and s.last_seen >= since and s.status is StoryStatus.OPEN
        ]
        return [_copy(s) for s in sorted(found, key=lambda s: (s.last_seen, s.id))]

    async def stories(
        self, since: datetime, ticker: str | None = None, limit: int = 100
    ) -> list[Story]:
        """Every story (open or closed) seen since ``since``, newest first."""
        found = [
            s
            for s in self._stories.values()
            if s.last_seen >= since and (ticker is None or s.ticker == ticker)
        ]
        found.sort(key=lambda s: (s.last_seen, s.id), reverse=True)
        return [_copy(s) for s in found[: max(limit, 0)]]

    # ------------------------------------------------------------ alerts and digests
    async def add_alert(self, a: Alert, *, persist: Callable[[Alert], None] | None = None) -> bool:
        """A new alert. Refused when its dedupe key is taken, by a row held here or by one
        that is no longer held (evicted, or older than the hot window at start-up). The gates
        derive the id from the key, so a retired key is refused whatever the id."""
        if a.dedupe_key in self._retired_keys:
            return False
        return self._add_alert(a, own=False, persist=persist)

    def _add_alert(
        self, a: Alert, *, own: bool, persist: Callable[[Alert], None] | None = None
    ) -> bool:
        """``own``: the caller made ``a`` for this store and keeps no reference to it, so
        it is stored as it is (the copy is most of the cost of loading a large cache).
        Keep the accepted hot row even if the outbox write (``persist``) fails, as on the
        live path. A row coming back may take over its own retired key."""
        key = a.dedupe_key
        if key in self._alert_keys or a.id in self._alerts:
            return False
        if self._retired_keys.get(key, a.id) != a.id:
            return False
        self._retired_keys.pop(key, None)
        self._alerts[a.id] = a if own else _copy(a)
        self._alert_keys[key] = a.id
        if persist is not None:
            persist(a)
        return True

    def alert_by_id(self, alert_id: str) -> Alert | None:
        """Return a copy including the merged delivery marks [O-67]."""
        row = self._alerts.get(alert_id)
        return _copy(row) if row is not None else None

    async def restore_alert(
        self, a: Alert, *, own: bool = False, persist: Callable[[Alert], None] | None = None
    ) -> bool:
        """Combine restart copies by ID. Keep the newest content and earliest delivery
        per channel, including marks missing from a subsequent reason patch [O-67].

        Copies of one alert can disagree without one being newer (an outbox row written
        before members joined in the same poll, the cache row after). What any copy says
        was delivered stays: the members and their dated joins are the union [O-77].

        A row put back (read from Mongo, the event log, a snapshot or the outbox) may take
        over its own retired key, unlike ``add_alert``. ``persist`` runs only when the row
        is new here."""
        current = self._alerts.get(a.id)
        if current is None:
            return self._add_alert(a, own=own, persist=persist)
        # Mongo keeps milliseconds: a copy newer by less than that is the same version, and
        # the copy already held stays (its precision included).
        later = a.updated_at - current.updated_at >= timedelta(milliseconds=1)
        newer, older = (a, current) if later else (current, a)
        joined = self._join_copies(newer, older)
        if joined is not None:
            self._merge_delivery(joined, a)
            await self.update_alert(joined)
        elif newer is a:
            await self.update_alert(a)
        else:
            self._merge_delivery(current, a)
        return False

    @staticmethod
    def _join_copies(newer: Alert, older: Alert) -> Alert | None:
        """``newer`` with the members and ``member joined`` lines only ``older`` has; None
        when it lacks nothing, or when the two are not copies of one alert."""
        if abs(newer.created_at - older.created_at) >= timedelta(milliseconds=1):
            return None  # the id was made again: another alert (fix round 8)
        tickers = list(dict.fromkeys([*newer.tickers, *older.tickers]))
        members = list(dict.fromkeys([*newer.members, *older.members]))
        lines = [
            ln
            for ln in older.gate_trace
            if ln.startswith(MEMBER_JOINED) and ln not in newer.gate_trace
        ]
        if tickers == newer.tickers and members == newer.members and not lines:
            return None
        return newer.model_copy(
            deep=True,
            update={
                "tickers": tickers,
                "members": members,
                "gate_trace": [*newer.gate_trace, *lines],
            },
        )

    @staticmethod
    def _merge_delivery(target: Alert, other: Alert) -> None:
        for channel, stamp in other.delivered.items():
            target.delivered[channel] = min(stamp, target.delivered.get(channel, stamp))

    def retire_alert_key(self, key: str, alert_id: str) -> None:
        """Remember the dedupe key of an alert row that is not kept here (older than the hot
        window), exactly as if it had been evicted: a second alert with that key is refused,
        the row itself may still come back. A key a live row holds is left alone."""
        if key not in self._alert_keys:
            self._retired_keys.setdefault(key, alert_id)

    async def update_alert(
        self, a: Alert, *, persist: Callable[[Alert], None] | None = None
    ) -> None:
        old = self._alerts.get(a.id)
        if old is None:
            raise KeyError(f"unknown alert {a.id!r}")
        new_key = a.dedupe_key
        owner = self._alert_keys.get(new_key, self._retired_keys.get(new_key))
        if owner is not None and owner != a.id:
            raise AlertKeyConflict(f"dedupe key {new_key!r} already belongs to alert {owner!r}")
        stored = _copy(a)
        self._merge_delivery(stored, old)
        del self._alert_keys[old.dedupe_key]
        if old.dedupe_key != new_key:
            self.retire_alert_key(old.dedupe_key, a.id)
        self._retired_keys.pop(new_key, None)
        self._alerts[a.id] = stored
        self._alert_keys[new_key] = a.id
        if persist is not None:
            persist(stored)

    async def alerts(
        self,
        since: datetime | None = None,
        symbol: str | None = None,
        after_seq: int | None = None,
        limit: int = 100,
        tiers: Collection[Tier] | None = None,
    ) -> list[Alert]:
        """Oldest first, ordered by (seq, created_at, id); ``after_seq`` is the stream cursor."""
        wanted = set(tiers) if tiers is not None else None
        sym = symbol.upper() if symbol is not None else None
        found = [
            a
            for a in self._alerts.values()
            if (since is None or a.created_at >= since)
            and (sym is None or sym in {t.upper() for t in a.tickers})
            and (after_seq is None or (a.seq is not None and a.seq > after_seq))
            and (wanted is None or a.tier in wanted)
        ]
        found.sort(key=_alert_order)
        return [_copy(a) for a in found[: max(limit, 0)]]

    async def alerts_on(self, session_day: date) -> list[Alert]:
        found = [a for a in self._alerts.values() if a.session_day == session_day]
        return [_copy(a) for a in sorted(found, key=_alert_order)]

    async def add_digest(self, d: Digest) -> None:
        self._digests[d.id] = _copy(d)

    async def latest_digest(self) -> Digest | None:
        if not self._digests:
            return None
        d = max(self._digests.values(), key=lambda d: (d.created_at, d.id))
        return _copy(d)

    # ------------------------------------------------------------ ingest state
    def cached_rejects(self) -> IngestState | None:
        return self._ingest.get(FUTURE_REJECTS_KEY)

    def queue_rejects(self, state: IngestState) -> None:
        self._ingest[state.key] = state

    async def get_ingest_state(self, key: str) -> IngestState | None:
        return self._ingest.get(key)

    async def set_ingest_state(self, s: IngestState) -> None:
        self._ingest[s.key] = s

    # ------------------------------------------------------------ retention
    async def compact(
        self,
        kind: str,
        from_tier: int,
        to_tier: int,
        older_than: datetime,
        unset_fields: Sequence[str],
        *,
        skip_alerted: bool = False,
        non_alerted_fields: Sequence[str] = (),
    ) -> int:
        """Like Mongo ``update_many({tier: from, age < older_than}, {$unset, $set: {tier}})``.
        Unset fields go back to their model default. Forever fields are refused [D-12]."""
        coll: dict[str, Any] = self._collection(kind)
        models: dict[str, type[BaseModel]] = {
            "articles": Article,
            "stories": Story,
            "alerts": Alert,
        }
        model = models[kind]
        fields = [*unset_fields, *non_alerted_fields]
        forbidden = FOREVER_FIELDS[kind].intersection(fields)
        if forbidden:
            raise ValueError(f"{kind}: {sorted(forbidden)} are kept forever and cannot be unset")
        if (skip_alerted or non_alerted_fields) and kind != "stories":
            raise ValueError("skip_alerted only applies to stories")
        alerted = (
            {a.story_id for a in self._alerts.values()}
            if skip_alerted or non_alerted_fields
            else set()
        )
        resets: dict[str, Any] = {}
        for name in fields:
            field = model.model_fields.get(name)
            if field is None:
                raise ValueError(f"{kind} has no field {name!r}")
            if field.is_required():
                raise ValueError(f"{kind}.{name} is required and cannot be unset")
            resets[name] = field.get_default(call_default_factory=True)
        tier_field, age_field = TIER_FIELD[kind], AGE_FIELD[kind]
        # Build and re-validate every new version first, then write: all or nothing.
        updated: dict[str, BaseModel] = {}
        for doc_id, doc in coll.items():
            if getattr(doc, tier_field) != from_tier or getattr(doc, age_field) >= older_than:
                continue
            if skip_alerted and doc_id in alerted:
                continue  # an alerted story keeps its detail until the unconditional step
            data = doc.model_dump()
            if doc_id in alerted:
                data.update({name: resets[name] for name in unset_fields})
            else:
                data.update(resets)
            data[tier_field] = to_tier
            updated[doc_id] = model.model_validate(data)  # raises if the result is invalid
        for doc_id, new in updated.items():
            if kind == "alerts":
                assert isinstance(new, Alert)
                old_key = coll[doc_id].dedupe_key
                if self._alert_keys.get(old_key) == doc_id:
                    del self._alert_keys[old_key]
                self._alert_keys[new.dedupe_key] = doc_id
            coll[doc_id] = new
        return len(updated)

    def _collection(self, kind: str) -> dict[str, Any]:
        if kind == "articles":
            return self._articles
        if kind == "stories":
            return self._stories
        if kind == "alerts":
            return self._alerts
        raise ValueError(f"unknown kind {kind!r}; expected articles, stories or alerts")

    async def expire(self, now: datetime) -> int:
        """Emulate Mongo TTL: ticks older than 14 days, bars and digests past ``expire_at``."""
        removed = 0
        tick_cutoff = now - timedelta(days=TICK_TTL_DAYS)
        for sym, ticks in self._ticks.items():
            kept = [t for t in ticks if t.ts >= tick_cutoff]
            removed += len(ticks) - len(kept)
            self._ticks[sym] = kept
        for bar_id, bar in list(self._bars.items()):
            if bar.expire_at is not None and bar.expire_at < now:
                del self._bars[bar_id]
                removed += 1
        for dig_id, dig in list(self._digests.items()):
            if dig.expire_at is not None and dig.expire_at < now:
                del self._digests[dig_id]
                removed += 1
        return removed

    def evict_before(self, cutoff: datetime) -> int:
        """Forget rows older than ``cutoff`` (the DurableStore hot window). Not a TTL: the
        rows live on in the remote store. Open stories are kept whatever their age."""
        removed = 0
        for sym, ticks in self._ticks.items():
            kept = [t for t in ticks if t.ts >= cutoff]
            removed += len(ticks) - len(kept)
            self._ticks[sym] = kept
        for bar_id, bar in list(self._bars.items()):
            if bar.t < cutoff:
                del self._bars[bar_id]
                removed += 1
        for art_id, art in list(self._articles.items()):
            if art.published_at < cutoff:
                self._unindex_article(art)
                del self._articles[art_id]
                removed += 1
        for story_id, st in list(self._stories.items()):
            if st.last_seen < cutoff and st.status is StoryStatus.CLOSED:
                del self._stories[story_id]
                removed += 1
        for alert_id, al in list(self._alerts.items()):
            if al.created_at < cutoff:
                if self._alert_keys.get(al.dedupe_key) == alert_id:
                    del self._alert_keys[al.dedupe_key]
                    self._retired_keys[al.dedupe_key] = alert_id
                del self._alerts[alert_id]
                removed += 1
        return removed


def _alert_order(a: Alert) -> tuple[int, datetime, str]:
    return (a.seq if a.seq is not None else 2**62, a.created_at, a.id)
