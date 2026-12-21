"""MongoStore: the Store protocol on MongoDB with PyMongo's ``AsyncMongoClient`` (ARCH 14.4)
[D-11, O-11, O-12, O-22, O-67, research 05].

Collections (created idempotently by :meth:`MongoStore.init`, ARCH 14.4):

| collection         | shape and validator                         | key indexes                  |
|--------------------|---------------------------------------------|------------------------------|
| ``price_ticks``    | time series ts / meta{symbol,source}, TTL 14 d | meta.symbol + ts          |
| ``price_bars``     | ``_id = "SYM|res|ISO"``                     | symbol+res+t unique, TTL     |
| ``latest_prices``  | ``_id = symbol``                            |                              |
| ``articles``       | ``_id = url_key``; url, headline, one_line  | tickers+published_at, ids    |
| ``stories``        | ``_id = id``; headline, one_line, sources   | ticker+last_seen, tier       |
| ``alerts``         | ``_id = id``; reason, url, sources          | dedupe_key unique, seq order |
| ``digests``        | ``_id = id``                                | created_at, expire_at TTL    |
| ``ingest_state``   | ``_id = key``                               |                              |
| ``retention_runs`` | one doc per retention run                   | started_at TTL 90 d          |

BSON mapping lives only here. Articles are stored with ``url`` and ``headline`` (the model's
``canonical_url`` and ``title``), so the validator can name the forever fields directly.
Embeddings are BSON binary float32 vectors. Dates (``session_day``) are ISO strings and enums
their values. Mongo keeps datetimes to the millisecond, so microseconds are dropped.

``similar()`` runs Atlas ``$vectorSearch`` (``exact: true``, filtered by ticker and time) on
the ``articles_embedding`` index and falls back to loading those embeddings and ranking them
with the shared numpy cosine when the index is missing or not queryable [O-22].

``update_alert`` merges ``delivered`` marks with ``$min`` per key and never clears one [O-67].
Dedupe keys are enforced by a unique index, so ``add_alert`` is one ``insert_one``.
"""

from __future__ import annotations

import asyncio
import enum
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any, Final

from bson.binary import Binary, BinaryVectorDtype
from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, ReplaceOne
from pymongo.errors import CollectionInvalid, DuplicateKeyError, OperationFailure
from pymongo.operations import SearchIndexModel

from newsengine.clock import Clock
from newsengine.logging import get_logger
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
    TICK_TTL_DAYS,
    TIER_FIELD,
    AlertKeyConflict,
    check_compact,
)
from newsengine.store.ingest import FUTURE_REJECTS_KEY, RejectWriter, combine_rejects
from newsengine.store.vectors import check_query, rank_by_cosine

VECTOR_INDEX: Final[str] = "articles_embedding"
RECHECK_CALLS: Final[int] = 50  # without a clock: probe a missing index every 50 calls
DEFAULT_DIMS: Final[int] = 384  # MiniLM and the hashing embedder [O-19]
TICK_TTL_S: Final[int] = TICK_TTL_DAYS * 86_400  # 1209600
RUN_TTL_S: Final[int] = 90 * 86_400
ALERT_SORT: Final[list[tuple[str, int]]] = [
    ("seq_order", ASCENDING),
    ("created_at", ASCENDING),
    ("_id", ASCENDING),
]
SEQ_LAST: Final[int] = 2**62  # alerts without a seq sort last, like InMemoryStore
ALERT_EXTRA: Final[tuple[str, ...]] = ("dedupe_key", "tickers_uc", "seq_order")
ARTICLE_EXTRA: Final[tuple[str, ...]] = ("title_key",)
# Article model field -> stored field (the validator names url and headline)
ARTICLE_RENAMES: Final[dict[str, str]] = {"canonical_url": "url", "title": "headline"}

ClientFactory = Callable[..., Any]
log = get_logger(__name__)

# ---------------------------------------------------------------- validators [O-12, D-12]
_SOURCE_ITEM: Final[dict[str, Any]] = {
    "bsonType": "object",
    "required": ["url", "headline"],
    "properties": {"url": {"bsonType": "string"}, "headline": {"bsonType": "string"}},
}
VALIDATORS: Final[dict[str, dict[str, Any]]] = {
    "articles": {
        "$jsonSchema": {
            "bsonType": "object",
            "required": ["url", "headline", "one_line", "published_at"],
            "properties": {
                "url": {"bsonType": "string"},
                "headline": {"bsonType": "string"},
                "one_line": {"bsonType": "string"},
                "published_at": {"bsonType": "date"},
            },
        }
    },
    "stories": {
        "$jsonSchema": {
            "bsonType": "object",
            "required": ["headline", "one_line", "sources"],
            "properties": {
                "headline": {"bsonType": "string"},
                "one_line": {"bsonType": "string"},
                "sources": {"bsonType": "array", "items": _SOURCE_ITEM},
            },
        }
    },
    # an alert's one-liner is its reason; price-only rows have no URL (null), but the field
    # itself can never be removed
    "alerts": {
        "$jsonSchema": {
            "bsonType": "object",
            "required": ["reason", "url", "sources", "created_at"],
            "properties": {
                "reason": {"bsonType": "string"},
                "url": {"bsonType": ["string", "null"]},
                "sources": {"bsonType": "array", "items": _SOURCE_ITEM},
                "created_at": {"bsonType": "date"},
            },
        }
    },
}
VALIDATION_OPTS: Final[dict[str, str]] = {
    "validationLevel": "moderate",
    "validationAction": "error",
}

# (keys, options) per collection; every index is named so init() is idempotent
IndexSpec = tuple[list[tuple[str, int]], dict[str, Any]]
INDEXES: Final[dict[str, list[IndexSpec]]] = {
    "price_ticks": [([("meta.symbol", ASCENDING), ("ts", DESCENDING)], {"name": "symbol_ts"})],
    "price_bars": [
        (
            [("symbol", ASCENDING), ("res", ASCENDING), ("t", ASCENDING)],
            {"name": "symbol_res_t", "unique": True},
        ),
        ([("expire_at", ASCENDING)], {"name": "expire_at_ttl", "expireAfterSeconds": 0}),
    ],
    "articles": [
        ([("tickers", ASCENDING), ("published_at", DESCENDING)], {"name": "tickers_published"}),
        ([("provider_ids", ASCENDING)], {"name": "provider_ids"}),
        ([("title_key", ASCENDING)], {"name": "title_key"}),
        ([("tier", ASCENDING), ("published_at", ASCENDING)], {"name": "tier_published"}),
    ],
    "stories": [
        ([("ticker", ASCENDING), ("last_seen", DESCENDING)], {"name": "ticker_last_seen"}),
        ([("last_seen", DESCENDING)], {"name": "last_seen"}),
        ([("tier", ASCENDING), ("last_seen", ASCENDING)], {"name": "tier_last_seen"}),
    ],
    "alerts": [
        ([("dedupe_key", ASCENDING)], {"name": "dedupe_key_unique", "unique": True}),
        (
            [("seq_order", ASCENDING), ("created_at", ASCENDING), ("_id", ASCENDING)],
            {"name": "stream_order"},
        ),
        ([("created_at", DESCENDING)], {"name": "created_at"}),
        ([("tickers_uc", ASCENDING), ("created_at", DESCENDING)], {"name": "symbol_created"}),
        ([("session_day", ASCENDING)], {"name": "session_day"}),
        (
            [("tier_retention", ASCENDING), ("created_at", ASCENDING)],
            {"name": "tier_created"},
        ),
    ],
    "digests": [
        ([("created_at", DESCENDING)], {"name": "created_at"}),
        ([("expire_at", ASCENDING)], {"name": "expire_at_ttl", "expireAfterSeconds": 0}),
    ],
    "ingest_state": [],
    "latest_prices": [],
    "retention_runs": [
        ([("started_at", ASCENDING)], {"name": "started_at_ttl", "expireAfterSeconds": RUN_TTL_S}),
    ],
}
TIME_SERIES_OPTS: Final[dict[str, Any]] = {
    "timeseries": {"timeField": "ts", "metaField": "meta", "granularity": "seconds"},
    "expireAfterSeconds": TICK_TTL_S,
}


def vector_index_definition(dims: int = DEFAULT_DIMS) -> dict[str, Any]:
    """The Atlas Vector Search index on ``articles.embedding`` (1 of the 3 M0 slots)."""
    return {
        "fields": [
            {"type": "vector", "path": "embedding", "numDimensions": dims, "similarity": "cosine"},
            {"type": "filter", "path": "tickers"},
            {"type": "filter", "path": "published_at"},
        ]
    }


# ---------------------------------------------------------------- BSON mapping
def to_bson(value: Any) -> Any:
    """Plain Python from ``model_dump(mode="python")`` -> BSON-safe values: enums to their
    value, dates (not datetimes) to ISO strings, tuples to lists."""
    if isinstance(value, enum.Enum):
        return to_bson(value.value)
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): to_bson(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_bson(v) for v in value]
    return value


def vector_to_bson(v: Sequence[float] | None) -> Binary | list[float] | None:
    """Float32 binary vector; a non-finite vector stays a plain array (never matches)."""
    if v is None:
        return None
    floats = [float(x) for x in v]
    if not floats or not all(math.isfinite(x) for x in floats):
        return floats
    return Binary.from_vector(floats, BinaryVectorDtype.FLOAT32)


def vector_from_bson(v: Any) -> list[float] | None:
    if v is None:
        return None
    if isinstance(v, Binary):
        return [float(x) for x in v.as_vector().data]
    return [float(x) for x in v]


def article_to_doc(a: Article) -> dict[str, Any]:
    data = a.model_dump(mode="python")
    doc: dict[str, Any] = {"_id": data.pop("id")}
    for k, v in data.items():
        doc[ARTICLE_RENAMES.get(k, k)] = to_bson(v)
    doc["embedding"] = vector_to_bson(a.embedding)
    doc["title_key"] = a.title_key
    return doc


def article_from_doc(doc: Mapping[str, Any]) -> Article:
    back = {v: k for k, v in ARTICLE_RENAMES.items()}
    data: dict[str, Any] = {}
    for k, v in doc.items():
        if k == "_id":
            data["id"] = v
        elif k in ARTICLE_EXTRA or k == "_score":
            continue
        else:
            data[back.get(k, k)] = v
    if "embedding" in data:
        data["embedding"] = vector_from_bson(data["embedding"])
    return Article.model_validate(data)


def story_to_doc(s: Story) -> dict[str, Any]:
    data: dict[str, Any] = to_bson(s.model_dump(mode="python"))
    data["_id"] = data.pop("id")
    return data


def story_from_doc(doc: Mapping[str, Any]) -> Story:
    data = dict(doc)
    data["id"] = data.pop("_id")
    return Story.model_validate(data)


def alert_to_doc(a: Alert) -> dict[str, Any]:
    data: dict[str, Any] = to_bson(a.model_dump(mode="python"))
    data["_id"] = data.pop("id")
    data["dedupe_key"] = a.dedupe_key
    data["tickers_uc"] = sorted({t.upper() for t in a.tickers})
    data["seq_order"] = a.seq if a.seq is not None else SEQ_LAST
    return data


def alert_from_doc(doc: Mapping[str, Any]) -> Alert:
    data = {k: v for k, v in doc.items() if k not in ALERT_EXTRA}
    data["id"] = data.pop("_id")
    return Alert.model_validate(data)


def _plain_to_doc(m: Any, key: str) -> dict[str, Any]:
    data: dict[str, Any] = to_bson(m.model_dump(mode="python"))
    data["_id"] = data.get(key)
    return data


def _plain_from_doc(doc: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if k != "_id"}


def tick_to_doc(t: PriceTick) -> dict[str, Any]:
    return {
        "ts": t.ts,
        "meta": {"symbol": t.symbol, "source": t.source},
        "price": t.price,
        "volume": t.volume,
        "session": t.session.value,
    }


def tick_from_doc(doc: Mapping[str, Any]) -> PriceTick:
    meta = doc.get("meta") or {}
    return PriceTick(
        ts=doc["ts"],
        symbol=meta["symbol"],
        source=meta["source"],
        price=doc["price"],
        volume=doc.get("volume"),
        session=doc["session"],
    )


def bar_to_doc(b: PriceBar) -> dict[str, Any]:
    data: dict[str, Any] = to_bson(b.model_dump(mode="python"))
    data["_id"] = b.bar_id
    return data


def mongo_field(kind: str, name: str) -> str:
    """Model field name -> stored field name (articles rename two forever fields)."""
    return ARTICLE_RENAMES.get(name, name) if kind == "articles" else name


# ---------------------------------------------------------------- the store
class MongoStore(RejectWriter):
    """``Store`` on MongoDB. ``client_factory`` is ``AsyncMongoClient`` in production and a
    fake in tests; it is called once, lazily, inside the running loop (the async client is
    not thread safe and belongs to one loop)."""

    def __init__(
        self,
        uri: str,
        db: str = "newsengine",
        client_factory: ClientFactory = AsyncMongoClient,
        *,
        vector_index: str = VECTOR_INDEX,
        vector_dims: int = DEFAULT_DIMS,
        client_kwargs: Mapping[str, Any] | None = None,
        clock: Clock | None = None,
        vector_recheck_s: float = 600.0,
    ) -> None:
        self._uri = uri
        self.db_name = db
        self._factory = client_factory
        self.vector_index = vector_index
        self.vector_dims = vector_dims
        self._client_kwargs: dict[str, Any] = {
            "tz_aware": True,
            "serverSelectionTimeoutMS": 5000,
            "appname": "newsengine",
            **(client_kwargs or {}),
        }
        self._client: Any = None
        self._vector_ready: bool | None = None  # None = not probed yet
        # a missing or failing vector index is probed again after ``vector_recheck_s`` of
        # ``clock`` time (or every RECHECK_CALLS similar() calls without a clock)
        self._clock = clock
        self.vector_recheck_s = vector_recheck_s
        self._vector_checked: float | None = None
        self._vector_calls = 0
        self.setup_actions: list[str] = []  # what the last setup() did (for `db init`)
        self._reject_load: asyncio.Task[None] | None = None
        self._reject_cache: IngestState | None = None
        self.missing: list[str] = []  # what init() found missing (needs `db init`)

    # ------------------------------------------------------------ plumbing
    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self._factory(self._uri, **self._client_kwargs)
        return self._client

    @property
    def db(self) -> Any:
        return self.client[self.db_name]

    def _coll(self, name: str) -> Any:
        return self.db[name]

    @staticmethod
    async def _to_list(cursor: Any) -> list[dict[str, Any]]:
        return list(await cursor.to_list(None))

    # ------------------------------------------------------------ lifecycle
    async def init(self) -> None:
        """Engine start: read-only check that ``db init`` was run. Needs only ``readWrite``
        (listCollections, listIndexes); creates nothing, so a plain Atlas user works. Missing
        collections or indexes are logged loudly and listed in ``missing``."""
        db = self.db
        existing = set(await db.list_collection_names())
        missing: list[str] = []
        for name, specs in INDEXES.items():
            if name not in existing:
                missing.append(f"collection {name}")
                continue
            info = await db[name].index_information()
            missing += [f"index {name}.{o['name']}" for _, o in specs if o["name"] not in info]
        self.missing = missing
        self._vector_ready = None
        if missing:
            log.warning(
                "mongo.setup_missing",
                missing=missing[:20],
                hint="run `python -m newsengine db init` once with an admin user",
            )

    async def setup(self) -> None:
        """Admin step (``db init``, run once by Danny with a dbAdmin user): collections,
        validators and indexes, idempotently. Existing collections get their validator
        re-applied with ``collMod`` (never a second create); ``create_index`` with the same
        name and keys is a no-op on the server."""
        db = self.db
        actions: list[str] = []
        existing = set(await db.list_collection_names())
        for name in INDEXES:
            if name in existing:
                if name in VALIDATORS:
                    await db.command(
                        {"collMod": name, "validator": VALIDATORS[name], **VALIDATION_OPTS}
                    )
                    actions.append(f"validator {name}")
                continue
            opts: dict[str, Any] = {}
            if name == "price_ticks":
                opts = dict(TIME_SERIES_OPTS)
            elif name in VALIDATORS:
                opts = {"validator": VALIDATORS[name], **VALIDATION_OPTS}
            try:
                await db.create_collection(name, **opts)
                actions.append(f"create {name}")
            except CollectionInvalid:  # created by another process in between
                pass
        for name, specs in INDEXES.items():
            coll = db[name]
            for keys, opts in specs:
                await coll.create_index(keys, **opts)
                actions.append(f"index {name}.{opts['name']}")
        self.setup_actions = actions
        self.missing = []
        self._vector_ready = None

    def start_reject_load(self) -> None:
        """Only a direct poller needs this. DurableStore already reads all watermarks."""
        if self._reject_load is None:
            self._reject_load = asyncio.create_task(self._load_rejects())

    async def _load_rejects(self) -> None:
        try:
            self._reject_cache = await self.get_ingest_state(FUTURE_REJECTS_KEY)
        except Exception as exc:
            self._reject_load = None
            log.warning("store.reject_load_failed", error=type(exc).__name__)

    def cached_rejects(self) -> IngestState | None:
        return self._reject_cache

    async def _save_rejects(self, state: IngestState) -> None:
        # A slow startup read must not let a new sighting overwrite earlier ones.
        if self._reject_load is not None:
            await asyncio.shield(self._reject_load)
        if self._reject_load is None:
            return
        assert state.last_success is not None
        merged = combine_rejects(self._reject_cache, state, state.last_success)
        await self.set_ingest_state(merged)
        self._reject_cache = merged

    async def close(self) -> None:
        if self._reject_load is not None:
            self._reject_load.cancel()
            self._reject_load = None
        if self._reject_writer is not None:
            self._reject_writer.cancel()
        if self._client is not None:
            client, self._client = self._client, None
            await client.close()

    async def ping(self) -> bool:
        try:
            await self.client.admin.command("ping")
        except Exception:
            return False
        return True

    # ------------------------------------------------------------ prices
    async def add_ticks(self, ticks: Sequence[PriceTick]) -> None:
        if ticks:
            await self._coll("price_ticks").insert_many(
                [tick_to_doc(t) for t in ticks], ordered=False
            )

    async def ticks(self, symbol: str, start: datetime, end: datetime) -> list[PriceTick]:
        """Ticks in ``[start, end]``. A time series has no unique index, so an outbox replay
        can store one observation twice: duplicates by (ts, source) are dropped here."""
        cursor = self._coll("price_ticks").find(
            {"meta.symbol": symbol, "ts": {"$gte": start, "$lte": end}},
            sort=[("ts", ASCENDING), ("meta.source", ASCENDING)],
        )
        out: list[PriceTick] = []
        seen: set[tuple[datetime, str]] = set()
        for doc in await self._to_list(cursor):
            t = tick_from_doc(doc)
            if (t.ts, t.source) not in seen:
                seen.add((t.ts, t.source))
                out.append(t)
        return out

    async def upsert_bars(self, bars: Sequence[PriceBar]) -> None:
        if bars:
            ops = [ReplaceOne({"_id": b.bar_id}, bar_to_doc(b), upsert=True) for b in bars]
            await self._coll("price_bars").bulk_write(ops, ordered=True)

    async def bars(self, symbol: str, res: str, start: datetime, end: datetime) -> list[PriceBar]:
        cursor = self._coll("price_bars").find(
            {"symbol": symbol, "res": res, "t": {"$gte": start, "$lte": end}},
            sort=[("t", ASCENDING)],
        )
        return [PriceBar.model_validate(_plain_from_doc(d)) for d in await self._to_list(cursor)]

    async def set_latest(self, p: LatestPrice) -> None:
        await self._coll("latest_prices").replace_one(
            {"_id": p.symbol}, _plain_to_doc(p, "symbol"), upsert=True
        )

    async def latest(self, symbol: str) -> LatestPrice | None:
        doc = await self._coll("latest_prices").find_one({"_id": symbol})
        return LatestPrice.model_validate(_plain_from_doc(doc)) if doc else None

    async def all_latest(self) -> list[LatestPrice]:
        cursor = self._coll("latest_prices").find({}, sort=[("_id", ASCENDING)])
        return [LatestPrice.model_validate(_plain_from_doc(d)) for d in await self._to_list(cursor)]

    # ------------------------------------------------------------ news
    async def find_exact(
        self, provider_id: str | None, url_key: str, title_key: str
    ) -> Article | None:
        """Same precedence as InMemoryStore: provider id, then url_key, then title_key."""
        coll = self._coll("articles")
        doc = None
        if provider_id is not None:
            check_provider_key(provider_id)
            doc = await coll.find_one({"provider_ids": provider_id})
        if doc is None:
            doc = await coll.find_one({"_id": url_key})
        if doc is None:
            doc = await coll.find_one({"title_key": title_key})
        return article_from_doc(doc) if doc is not None else None

    async def upsert_article(self, a: Article) -> bool:
        res = await self._coll("articles").replace_one(
            {"_id": a.id}, article_to_doc(a), upsert=True
        )
        return res.upserted_id is not None

    @staticmethod
    def _ticker_since(ticker: str, since: datetime) -> dict[str, Any]:
        return {"tickers": ticker, "published_at": {"$gte": since}}

    async def recent_articles(self, ticker: str, since: datetime) -> list[Article]:
        cursor = self._coll("articles").find(
            self._ticker_since(ticker, since),
            sort=[("published_at", ASCENDING), ("_id", ASCENDING)],
        )
        return [article_from_doc(d) for d in await self._to_list(cursor)]

    def vector_pipeline(
        self, ticker: str, vector: Sequence[float], since: datetime, k: int
    ) -> list[dict[str, Any]]:
        """``$vectorSearch`` with ``exact: true`` filtered by ticker and time [O-22]."""
        return [
            {
                "$vectorSearch": {
                    "index": self.vector_index,
                    "path": "embedding",
                    "queryVector": [float(x) for x in vector],
                    "exact": True,
                    "filter": self._ticker_since(ticker, since),
                    "limit": k,
                }
            },
            {"$set": {"_score": {"$meta": "vectorSearchScore"}}},
        ]

    def _recheck_due(self) -> bool:
        if self._vector_ready is not False:
            return False
        if self._clock is None:
            return self._vector_calls % RECHECK_CALLS == 0
        last = self._vector_checked
        return last is None or self._clock.mono() - last >= self.vector_recheck_s

    async def vector_index_ready(self, *, refresh: bool = False) -> bool:
        """Whether the Atlas vector index exists and is queryable. Cached; probed again on
        ``refresh``, after ``init()``, and periodically while it is missing or failed, so an
        index created (or fixed) after start is picked up. Plain mongod answers an error."""
        if self._vector_ready is None or refresh or self._recheck_due():
            if self._clock is not None:
                self._vector_checked = self._clock.mono()
            try:
                cursor = await self._coll("articles").list_search_indexes(self.vector_index)
                found = await self._to_list(cursor)
                self._vector_ready = any(d.get("queryable", False) for d in found)
            except OperationFailure:
                self._vector_ready = False
        return self._vector_ready

    async def similar(
        self, ticker: str, vector: Sequence[float], since: datetime, k: int = 10
    ) -> list[tuple[Article, float]]:
        if k <= 0:
            return []
        check_query(vector)
        self._vector_calls += 1
        if await self.vector_index_ready():
            try:
                cursor = await self._coll("articles").aggregate(
                    self.vector_pipeline(ticker, vector, since, k)
                )
                docs = await self._to_list(cursor)
            except OperationFailure as exc:
                # e.g. dims mismatch or index dropped: fall back now, probe again later
                self._vector_ready = False
                if self._clock is not None:
                    self._vector_checked = self._clock.mono()
                log.warning("mongo.vector_search_failed", code=exc.code, detail=str(exc)[:200])
            else:
                # Atlas cosine score is (1 + cos) / 2; report the plain cosine like numpy
                hits = [(article_from_doc(d), 2.0 * float(d["_score"]) - 1.0) for d in docs]
                hits.sort(key=lambda pair: (-pair[1], pair[0].id))
                return hits[:k]
        return self._fallback_rank(await self.recent_articles(ticker, since), vector, k)

    @staticmethod
    def _fallback_rank(
        articles: list[Article], vector: Sequence[float], k: int
    ) -> list[tuple[Article, float]]:
        return rank_by_cosine(articles, vector, k)

    async def upsert_story(self, s: Story) -> None:
        await self._coll("stories").replace_one({"_id": s.id}, story_to_doc(s), upsert=True)

    async def get_story(self, story_id: str) -> Story | None:
        doc = await self._coll("stories").find_one({"_id": story_id})
        return story_from_doc(doc) if doc is not None else None

    async def active_stories(self, ticker: str, since: datetime) -> list[Story]:
        cursor = self._coll("stories").find(
            {"ticker": ticker, "last_seen": {"$gte": since}, "status": StoryStatus.OPEN.value},
            sort=[("last_seen", ASCENDING), ("_id", ASCENDING)],
        )
        return [story_from_doc(d) for d in await self._to_list(cursor)]

    async def stories(
        self, since: datetime, ticker: str | None = None, limit: int = 100
    ) -> list[Story]:
        if limit <= 0:
            return []
        query: dict[str, Any] = {"last_seen": {"$gte": since}}
        if ticker is not None:
            query["ticker"] = ticker
        cursor = self._coll("stories").find(
            query, sort=[("last_seen", DESCENDING), ("_id", DESCENDING)], limit=limit
        )
        return [story_from_doc(d) for d in await self._to_list(cursor)]

    # ------------------------------------------------------------ alerts and digests
    async def add_alert(self, a: Alert) -> bool:
        """One insert; the unique ``_id`` and ``dedupe_key`` indexes decide duplicates."""
        try:
            await self._coll("alerts").insert_one(alert_to_doc(a))
        except DuplicateKeyError:
            return False
        return True

    async def restore_alert(self, a: Alert) -> bool:
        """Same insert: the unique indexes already keep an existing row as it is."""
        return await self.add_alert(a)

    @staticmethod
    def update_alert_ops(a: Alert) -> dict[str, Any]:
        """``$set`` every field but ``delivered``; ``$min`` each delivered mark, so a mark is
        added once, keeps its earliest time, and is never cleared by a stale copy [O-67]."""
        doc = alert_to_doc(a)
        doc.pop("_id")
        delivered = doc.pop("delivered", {}) or {}
        update: dict[str, Any] = {"$set": doc}
        if delivered:
            for key in delivered:
                if not key or "." in key or key.startswith("$"):
                    raise ValueError(f"bad delivered mark {key!r}")
            update["$min"] = {f"delivered.{k}": t for k, t in delivered.items()}
        return update

    async def update_alert(self, a: Alert) -> None:
        """Update the stored row of this very alert. An alert's creation time never
        changes, so a row with the same id and another creation time is an alert that was
        delivered before and made again by an engine that had lost its history: that row
        stays exactly as it is [O-38, O-41]."""
        coll = self._coll("alerts")
        made = a.created_at  # compared as Mongo keeps it: to the millisecond
        made = made.replace(microsecond=made.microsecond // 1000 * 1000)
        try:
            res = await coll.update_one({"_id": a.id, "created_at": made}, self.update_alert_ops(a))
        except DuplicateKeyError as exc:
            msg = f"dedupe key {a.dedupe_key!r} already belongs to another alert"
            raise AlertKeyConflict(msg) from exc
        if res.matched_count == 0:
            if await coll.find_one({"_id": a.id}) is None:
                raise KeyError(f"unknown alert {a.id!r}")
            log.warning("mongo.alert_kept", alert_id=a.id, reason="made again after delivery")

    @staticmethod
    def alerts_query(
        since: datetime | None,
        symbol: str | None,
        after_seq: int | None,
        tiers: Collection[Tier] | None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {}
        if since is not None:
            query["created_at"] = {"$gte": since}
        if symbol is not None:
            query["tickers_uc"] = symbol.upper()
        if after_seq is not None:
            query["seq"] = {"$gt": after_seq}
        if tiers is not None:
            query["tier"] = {"$in": sorted(Tier(t).value for t in tiers)}
        return query

    async def alerts(
        self,
        since: datetime | None = None,
        symbol: str | None = None,
        after_seq: int | None = None,
        limit: int = 100,
        tiers: Collection[Tier] | None = None,
    ) -> list[Alert]:
        if limit <= 0:
            return []
        cursor = self._coll("alerts").find(
            self.alerts_query(since, symbol, after_seq, tiers), sort=ALERT_SORT, limit=limit
        )
        return [alert_from_doc(d) for d in await self._to_list(cursor)]

    async def alerts_for_stories(self, story_ids: Collection[str], before: datetime) -> list[Alert]:
        """Alert rows of these stories created before ``before``: the rows a restart's
        warm-up window misses although their stories are still live (DurableStore)."""
        if not story_ids:
            return []
        cursor = self._coll("alerts").find(
            {"story_id": {"$in": sorted(story_ids)}, "created_at": {"$lt": before}},
            sort=ALERT_SORT,
        )
        return [alert_from_doc(d) for d in await self._to_list(cursor)]

    async def alerts_on(self, session_day: date) -> list[Alert]:
        cursor = self._coll("alerts").find(
            {"session_day": session_day.isoformat()}, sort=ALERT_SORT
        )
        return [alert_from_doc(d) for d in await self._to_list(cursor)]

    async def add_digest(self, d: Digest) -> None:
        await self._coll("digests").replace_one({"_id": d.id}, _plain_to_doc(d, "id"), upsert=True)

    async def latest_digest(self) -> Digest | None:
        doc = await self._coll("digests").find_one(
            {}, sort=[("created_at", DESCENDING), ("_id", DESCENDING)]
        )
        return Digest.model_validate(_plain_from_doc(doc)) if doc else None

    # ------------------------------------------------------------ ingest state
    async def get_ingest_state(self, key: str) -> IngestState | None:
        doc = await self._coll("ingest_state").find_one({"_id": key})
        return IngestState.model_validate(_plain_from_doc(doc)) if doc else None

    async def all_ingest_states(self) -> list[IngestState]:
        """Every watermark (a handful): DurableStore loads them all at start."""
        cursor = self._coll("ingest_state").find({}, sort=[("_id", ASCENDING)])
        return [IngestState.model_validate(_plain_from_doc(d)) for d in await self._to_list(cursor)]

    async def set_ingest_state(self, s: IngestState) -> None:
        await self._coll("ingest_state").replace_one(
            {"_id": s.key}, _plain_to_doc(s, "key"), upsert=True
        )

    # ------------------------------------------------------------ retention
    @staticmethod
    def compact_ops(
        kind: str, from_tier: int, to_tier: int, older_than: datetime, unset_fields: Sequence[str]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """(filter, update) for one compaction step: one ``update_many`` per step."""
        check_compact(kind, unset_fields)
        tier_field, age_field = TIER_FIELD[kind], AGE_FIELD[kind]
        query = {tier_field: from_tier, age_field: {"$lt": older_than}}
        update: dict[str, Any] = {"$set": {tier_field: to_tier}}
        if unset_fields:
            update["$unset"] = {mongo_field(kind, f): "" for f in unset_fields}
        return query, update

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
        """Unset ``unset_fields`` and move the tier, for rows at ``from_tier`` older than
        ``older_than``. The validators refuse any update that would drop a forever field."""
        check_compact(kind, unset_fields, skip_alerted=skip_alerted)
        query, update = self.compact_ops(kind, from_tier, to_tier, older_than, unset_fields)
        plain = 0
        if non_alerted_fields:
            plain = await self.compact(
                kind,
                from_tier,
                to_tier,
                older_than,
                [*unset_fields, *non_alerted_fields],
                skip_alerted=True,
            )
        if skip_alerted:
            # "alerted" comes from the alert rows (Story.alerted_tier is never set) [O-74]
            due = [d["_id"] for d in await self._to_list(self._coll(kind).find(query))]
            if not due:
                return 0
            rows = await self._to_list(self._coll("alerts").find({"story_id": {"$in": due}}))
            alerted = {r.get("story_id") for r in rows}
            query = {**query, "_id": {"$in": [i for i in due if i not in alerted]}}
        res = await self._coll(kind).update_many(query, update)
        return plain + int(res.matched_count)

    async def expire(self, now: datetime) -> int:
        """Server TTL indexes do the deleting (every 60 s, per bucket for ticks). This also
        deletes what is already due, so reads never see expired rows and the contract holds."""
        removed = 0
        for name, query in (
            ("price_bars", {"expire_at": {"$lt": now}}),
            ("digests", {"expire_at": {"$lt": now}}),
            ("price_ticks", {"ts": {"$lt": now - timedelta(days=TICK_TTL_DAYS)}}),
        ):
            try:
                res = await self._coll(name).delete_many(query)
            except OperationFailure:  # e.g. time series delete on a pre-7.0 server: TTL only
                continue
            removed += int(res.deleted_count)
        return removed

    async def add_retention_run(self, run: Mapping[str, Any]) -> None:
        await self._coll("retention_runs").insert_one(to_bson(dict(run)))

    # ------------------------------------------------------------ vector index admin
    async def create_vector_index(self) -> str:
        """Create the Atlas Vector Search index (``db init --vector-index``)."""
        model = SearchIndexModel(
            definition=vector_index_definition(self.vector_dims),
            name=self.vector_index,
            type="vectorSearch",
        )
        try:
            name = await self._coll("articles").create_search_index(model)
        except OperationFailure as exc:
            if "already exists" in str(exc).lower() or getattr(exc, "code", None) == 68:
                return self.vector_index
            raise
        self._vector_ready = None
        return str(name)


__all__ = [
    "INDEXES",
    "TIME_SERIES_OPTS",
    "VALIDATORS",
    "VECTOR_INDEX",
    "MongoStore",
    "vector_index_definition",
]
