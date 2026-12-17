# Research 05: MongoDB design

Topic owner: researcher (topic 05). Date: 17 Dec 2026. Status: findings + proposal, ready for the planner.

Relevant decisions: D-05 (last known state cached), D-10 (backfill + digest), D-11 (MongoDB: time series for prices, documents for news, vector search for dedupe), D-12 (retention tiers 2w / 1m / 3m / 6m / 12m, links forever), D-16 (extended hours flag), D-23 (cloud box cannot reach MongoDB, build against a stand-in).

## TL;DR

| Question | Answer |
|---|---|
| Driver | PyMongo `AsyncMongoClient` (PyMongo >= 4.13). Motor is deprecated and past its end of life date |
| Prices | Raw ticks in one time series collection (`granularity: "seconds"`, `expireAfterSeconds` = 14 days). Rolled-up OHLCV bars in a normal collection with a unique index and a per-document `expire_at` TTL |
| Why bars are not a time series collection | `$merge` cannot write into a time series collection, time series have no unique indexes and no schema validation. Bars need idempotent upserts |
| News, events, alerts, digests | Normal collections. Never TTL-deleted: compacted in place by a retention job that `$unset`s heavy fields. `url + headline + one_line` is never removed |
| Rollups | Pure Python (OHLCV from finer bars), run by a retention job with an injected clock. Same code works on the in-memory store. Mongo-side `$group` + `$dateTrunc` + `$merge` is an optional optimisation only |
| Free tier | M0: 0.5 GB, 100 ops/s, MongoDB 8.0, max 3 search/vector indexes. Our 12 month footprint estimate is roughly 60 to 120 MB, so M0 is enough |
| Vector search | Works on M0 (3 index cap). Keep a Python brute force fallback (only a few thousand recent embeddings ever exist) |
| Tests | Do not rely on mongomock / mongomock-motor. Use a repository interface with an `InMemoryStore` as the stand-in, plus one shared contract test suite that also runs against real Mongo when `MONGODB_URI` is set (Danny: `mongodb/mongodb-atlas-local` Docker image) |

## 1. Findings from the docs

### 1.1 Time series collections

- Bucket span by granularity: `"seconds"` (default) = 1 hour, `"minutes"` = 24 hours, `"hours"` = 30 days. Source: [timeseries automatic removal](https://www.mongodb.com/docs/manual/core/timeseries/timeseries-automatic-removal/)
- A bucket holds at most 1000 measurements or 125 KB. Granularity / custom bucket params can be increased later but never decreased; `bucketMaxSpanSeconds` and `bucketRoundingSeconds` must be equal. `timeField` and `metaField` cannot be changed after creation. Source: [timeseries limitations](https://www.mongodb.com/docs/manual/core/timeseries/timeseries-limitations/)
- TTL: `expireAfterSeconds` on the collection. Deletion is per bucket: "Once all documents in a bucket are expired, the background task that removes expired buckets removes the bucket during the next run" (runs every 60 s, can lag under load). So with `"seconds"` granularity, data can live up to about 1 hour past expiry. Irrelevant for us. Source: [automatic removal](https://www.mongodb.com/docs/manual/core/timeseries/timeseries-automatic-removal/)
- 7.0+: partial TTL indexes on time series are allowed; key must be the `timeField` and the filter must be on the `metaField`. A collection-level TTL shorter than the index TTL wins. Source: [TTL indexes](https://www.mongodb.com/docs/manual/core/index-ttl/)
- Updates: may only match on and modify the `metaField`, must be multi, no upsert. Source: [timeseries limitations](https://www.mongodb.com/docs/manual/core/timeseries/timeseries-limitations/)
- Deletes: the current docs do not spell it out. Community threads report that deletes by non-meta fields work on 7.0+ (with FCV 7.0) and fail before that ([forum 1](https://www.mongodb.com/community/forums/t/time-series-collection-limitation-still-present-in-version-7-0/237646), [forum 2](https://www.mongodb.com/community/forums/t/using-deletemany-with-time-series/270798)). Our design never needs manual deletes on the time series (TTL only), so this does not matter.
- Not supported on time series: unique indexes, text indexes, schema validation rules, change streams, writes inside transactions, capped. No `_id` index by default. Max doc 4 MB.
- `$merge` cannot write into a time series collection (only `$out` can, and `$out` replaces the whole target). `$merge` from a time series into a normal collection is fine. Source: [timeseries limitations](https://www.mongodb.com/docs/manual/core/timeseries/timeseries-limitations/)
- Consequence: rollup targets (bars) must be normal collections.

### 1.2 TTL indexes on normal collections

- Single field only (compound indexes ignore `expireAfterSeconds`), field must be a date (or array of dates). Background task every 60 s, only on the primary. Change the value with `collMod`, not `createIndex`. Source: [TTL indexes](https://www.mongodb.com/docs/manual/core/index-ttl/)
- Pattern we use: a per-document `expire_at` date with `expireAfterSeconds: 0`. This lets one collection hold documents with different lifetimes (5 min bars vs 1 h bars).

### 1.3 Downsampling / materialized views

- MongoDB's documented pattern: `$group` by truncated date, then `$merge: { into: <target>, whenMatched: "replace" }` into a normal collection. Refresh "cannot be scheduled natively", so the app must run it. Source: [build materialized views on time series](https://www.mongodb.com/docs/v8.2/core/timeseries/timeseries-build-materialized-views/)
- `$setWindowFields` gives rolling windows with `range` + `unit` (`"minute"`, `"hour"`, `"day"`...). Useful for "% move over last N minutes" but we do not need it in the DB: the trigger engine already holds recent prices in memory. Source: [$setWindowFields](https://www.mongodb.com/docs/v7.0/reference/operator/aggregation/setWindowFields/)
- Recommendation: rollups in Python (tiny data: 5 symbols). Keeps one code path for Mongo and the in-memory store, and is testable offline.

### 1.4 Atlas free tiers

| Limit | M0 (Free) | Flex |
|---|---|---|
| Storage | 0.5 GB (uncompressed BSON + index bytes) | 5 GB |
| Ops/sec | 100 | 500 |
| Connections | 500 | 500 |
| Transfer | 10 GB in + 10 GB out per rolling 7 days | n/a on page |
| Server version | 8.0, not upgradable by you | n/a on page |
| Aggregation | max 50 stages, `allowDiskUse` ignored, 32 MB in-memory sort, no `$where` / map-reduce | 50 stages, 32 MB sort |
| Search + vector indexes | max 3 (any type) | max 10 |
| Collections | 500 total | 500 total |

Sources: [Free cluster limits](https://www.mongodb.com/docs/atlas/reference/free-shared-limitations/), [Flex limits](https://www.mongodb.com/docs/atlas/reference/flex-limitations/), [Vector Search limitations](https://www.mongodb.com/docs/vector-search/deployment/compatibility-limitations.md).

Vector Search runs on M0 (the limitations page gives a 3 index cap for Free clusters, and lists M0 among tiers for automated embedding). Embedding dimensions up to 8192.

Open point: the docs say M0 storage counts uncompressed BSON. It is not clear whether time series are counted compressed (buckets) or per measurement. Budget below assumes the worst case (uncompressed).

### 1.5 Async driver (2026)

- Motor README: "As of May 14th, 2025, Motor is deprecated in favor of the GA release of the PyMongo Async API." Bug fixes only until end of life on 14 May 2026; critical fixes only until 14 May 2027. Today (17 Dec 2026) Motor is past end of life. Source: [mongodb/motor](https://github.com/mongodb/motor)
- PyMongo changelog: 4.9 (Sep 2024) added a beta async API; 4.13 (14 May 2025): "The asynchronous API is now stable and no longer in beta." Source: [PyMongo changelog](https://pymongo.readthedocs.io/en/4.14.1/changelog.html)
- Migration notes: `from pymongo import AsyncMongoClient`; `find()` is sync and returns an `AsyncCursor` (`async for`, `await cursor.to_list()`); `to_list(0)` is invalid, use `to_list(None)`; `AsyncMongoClient` is NOT thread safe, one client per event loop; no `io_loop` / `connect` kwargs. Source: [Motor to PyMongo Async migration](https://www.mongodb.com/docs/languages/python/pymongo-driver/current/motor-async-migration/)
- Recommendation: `pymongo>=4.13,<5`. Create the client in the FastAPI lifespan, in the same loop as the engine. Do not add Motor.

### 1.6 Schema validation

- `$jsonSchema` validators on normal collections. `validationAction`: `error` (default), `warn`, `errorAndLog` (8.1+, so NOT available on M0's 8.0). Change with `collMod`. Source: [handle invalid documents](https://www.mongodb.com/docs/v8.2/core/schema-validation/handle-invalid-documents/)
- Time series collections do not support validation rules.
- Recommendation: Pydantic models are the main guard (they run in the in-memory store too). Add a small `$jsonSchema` on `articles` and `events` that only requires the forever fields (`url`, `headline`, `one_line`, dates), `validationAction: "error"`, `validationLevel: "moderate"`. This makes it impossible for a buggy compaction to strip the forever fields.

### 1.7 Test stand-ins

| Option | Verdict |
|---|---|
| `mongomock` | Sync only. Adapts to installed pymongo 4.x. Raises `NotImplementedError` for unsupported features rather than faking them. No time series, TTL or `$vectorSearch`. [README](https://github.com/mongomock/mongomock/blob/develop/README.rst) |
| `mongomock-motor` 0.0.36 (May 2025) | Mocks Motor's `AsyncIOMotorClient`, not PyMongo's `AsyncMongoClient`, "best effort". Wrong API for us. [PyPI](https://pypi.org/project/mongomock-motor/) |
| `mongodb/mongodb-atlas-local` Docker | Real `mongod` + `mongot`, supports Search and Vector Search locally, single-node replica set, `docker run -p 27017:27017 mongodb/mongodb-atlas-local`, connect with `?directConnection=true`. Cannot run on the cloud build box, ideal for Danny's laptop. [Docker Hub](https://hub.docker.com/r/mongodb/mongodb-atlas-local) |
| Repository pattern + `InMemoryStore` | Recommended. We own the behaviour (TTL, compaction, similarity) and drive it with a fake clock |

## 2. Proposed collections

Database: `newsengine`. All datetimes UTC (`datetime` with tzinfo stripped by BSON; the app treats them as UTC). Times shown in ISO for readability.

| Collection | Type | Purpose | Lifetime |
|---|---|---|---|
| `price_ticks` | time series | Every raw price poll/tick | TTL 14 d |
| `price_bars` | normal | OHLCV at 1m / 5m / 1h / 1d | per-doc `expire_at`; 1d bars forever |
| `latest_prices` | normal | One doc per symbol, last known state (D-05) | forever (upsert) |
| `articles` | normal | One doc per unique article URL | forever, compacted by age |
| `events` | normal | Clustered story (many articles, one ticker or more) | forever, compacted by age |
| `alerts` | normal | What the engine decided to tell Danny | forever, compacted at 3 m |
| `digests` | normal | "While you were away" digests | TTL 12 m (items link back to events, which keep links forever) |
| `ingest_state` | normal | Per source cursor + health, for backfill (D-10) and failover (D-05) | forever (upsert) |
| `retention_runs` | normal | Log of retention job runs (idempotency + debugging) | TTL 90 d |

### 2.1 `price_ticks` (time series)

```js
db.createCollection("price_ticks", {
  timeseries: { timeField: "ts", metaField: "meta", granularity: "seconds" },
  expireAfterSeconds: 1209600   // 14 days
})
```

```json
{
  "ts": "2026-12-17T14:31:05Z",
  "meta": { "symbol": "NVDA", "source": "finnhub" },
  "price": 142.37,
  "volume": 1200,
  "session": "regular"
}
```

`session` is one of `pre`, `regular`, `post` (D-16). Kept out of `meta` so buckets stay per symbol+source.

### 2.2 `price_bars` (normal collection)

```json
{
  "_id": "NVDA|5m|2026-12-03T14:30:00Z",
  "symbol": "NVDA",
  "res": "5m",
  "t": "2026-12-03T14:30:00Z",
  "o": 141.9, "h": 142.6, "l": 141.7, "c": 142.4, "v": 183400,
  "n": 20,
  "session": "regular",
  "expire_at": "2027-03-03T14:30:00Z"
}
```

Deterministic `_id` makes every rollup an idempotent upsert (replace). `n` = source points merged, useful for gap detection.

### 2.3 `latest_prices`

```json
{
  "_id": "NVDA",
  "price": 142.37, "ts": "2026-12-17T14:31:05Z", "source": "finnhub",
  "prev_close": 136.10, "day_open": 137.00,
  "session": "regular", "stale": false
}
```

### 2.4 `articles`

```json
{
  "_id": "sha1:6f1c...e2",
  "url": "https://www.reuters.com/technology/nvidia-...",
  "headline": "Nvidia shares jump after China export licence approval",
  "one_line": "US grants Nvidia licences to ship H20 chips to China; shares up 5% pre-market.",
  "outlet": "Reuters",
  "source_api": "finnhub",
  "tickers": ["NVDA"],
  "published_at": "2026-12-17T12:05:00Z",
  "fetched_at": "2026-12-17T12:06:10Z",
  "event_id": "evt_20261217_nvda_01",
  "news_type": "government",
  "snippet": "The US Commerce Department ...",
  "raw": { "category": "company", "related": "NVDA" },
  "embedding": { "$binary": "<float32 vector, BSON vector subtype>" },
  "tier": 0
}
```

`one_line` for articles: provider summary trimmed to one sentence, or the headline when none (no Claude call per article; Claude only for events per D-13). Embedding stored as BSON binary vector (float32) to save space; optional, only while needed for dedupe.

### 2.5 `events`

```json
{
  "_id": "evt_20261217_nvda_01",
  "tickers": ["NVDA"],
  "news_type": "government",
  "weight": "heavy",
  "first_seen": "2026-12-17T12:05:00Z",
  "last_updated": "2026-12-17T12:40:00Z",
  "headline": "Nvidia shares jump after China export licence approval",
  "one_line": "Up 5.1% pre-market after the US approved H20 chip exports to China.",
  "outlet_count": 6,
  "sources": [
    { "url": "https://www.reuters.com/...", "headline": "Nvidia shares jump ...", "outlet": "Reuters" },
    { "url": "https://www.cnbc.com/...", "headline": "Nvidia rallies ...", "outlet": "CNBC" }
  ],
  "article_ids": ["sha1:6f1c...e2", "sha1:a9b0...11"],
  "price_move": { "pct": 5.1, "from": 136.10, "to": 143.04, "window_min": 35, "session": "pre", "extended": true },
  "price_path": [ { "t": "2026-12-17T12:00:00Z", "p": 136.1 }, { "t": "2026-12-17T12:35:00Z", "p": 143.04 } ],
  "summary_detail": "Longer Claude summary (2 to 4 sentences) ...",
  "alerted": true,
  "tier": 0
}
```

### 2.6 `alerts`

```json
{
  "_id": "alr_20261217_0001",
  "event_id": "evt_20261217_nvda_01",
  "symbol": "NVDA",
  "kind": "news_and_price",
  "created_at": "2026-12-17T12:41:00Z",
  "message": "NVDA +5.1% pre-market: US approved H20 chip exports to China.",
  "url": "https://www.reuters.com/...",
  "quiet_hours": true,
  "delivered": { "api_stream": "2026-12-17T12:41:01Z", "terminal": null },
  "digest_id": "dig_20261217_0800",
  "trigger_debug": { "threshold_pct": 4.0, "early_pct": 1.5, "outlets_15m": 6 },
  "tier": 0
}
```

`kind`: `price_only` (D-06), `news_and_price`, `early_news` (D-08).

### 2.7 `digests`

```json
{
  "_id": "dig_20261217_0800",
  "created_at": "2026-12-17T08:00:00Z",
  "window": { "from": "2026-12-16T18:00:00Z", "to": "2026-12-17T08:00:00Z" },
  "reason": "quiet_hours",
  "items": [
    { "event_id": "evt_...", "symbol": "NVDA", "headline": "...", "one_line": "...", "url": "https://..." }
  ],
  "expire_at": "2027-12-17T08:00:00Z"
}
```

### 2.8 `ingest_state`

```json
{ "_id": "news:finnhub", "kind": "news", "last_success": "2026-12-17T14:30:00Z", "cursor": "2026-12-17T14:29:12Z",
  "consecutive_failures": 0, "last_error": null }
```

## 3. Indexes

| Collection | Index | Why |
|---|---|---|
| `price_ticks` | `{ "meta.symbol": 1, ts: -1 }` | "ticks for NVDA in the last N minutes" (compound on meta + time is the recommended secondary index shape) |
| `price_bars` | `_id` (deterministic) | upsert key |
| `price_bars` | `{ symbol: 1, res: 1, t: -1 }` unique | range reads per symbol/resolution |
| `price_bars` | `{ expire_at: 1 }`, `expireAfterSeconds: 0` | per-doc TTL; docs without `expire_at` (1d bars) never expire |
| `articles` | `_id` = hash of canonical URL | dedupe on exact URL for free |
| `articles` | `{ tickers: 1, published_at: -1 }` | recent news per ticker |
| `articles` | `{ event_id: 1 }` | event detail |
| `articles` | `{ tier: 1, published_at: 1 }` | retention job scan |
| `articles` | Atlas Vector Search index `articles_embedding` on `embedding` with filter fields `tickers`, `published_at` | near-duplicate detection (1 of 3 allowed on M0) |
| `events` | `{ tickers: 1, last_updated: -1 }` | open events per ticker, clustering lookups |
| `events` | `{ tier: 1, first_seen: 1 }` | retention scan |
| `alerts` | `{ created_at: -1 }`, `{ symbol: 1, created_at: -1 }` | feed + per-symbol history |
| `alerts` | `{ event_id: 1 }` | alert dedupe (do not alert twice for one event) |
| `digests` | `{ created_at: -1 }`, `{ expire_at: 1 }` TTL 0 | latest digest, expiry |
| `retention_runs` | `{ started_at: 1 }` TTL 90 d | housekeeping |

Example vector index definition (Atlas UI or `create_search_index`):

```json
{
  "fields": [
    { "type": "vector", "path": "embedding", "numDimensions": 384, "similarity": "cosine" },
    { "type": "filter", "path": "tickers" },
    { "type": "filter", "path": "published_at" }
  ]
}
```

(`numDimensions` depends on the embedding model chosen in the dedupe research topic.)

## 4. Retention and rollup design (D-12)

### 4.1 Tiers

| Tier | Age | Prices | Articles | Events | Alerts |
|---|---|---|---|---|---|
| T0 | 0 to 14 d | raw ticks + 1m bars | everything (snippet, raw, embedding) | everything | everything |
| T1 | 14 d to 1 m | 5m bars (ticks gone via TTL) | drop `raw`, `snippet`, `embedding` | drop `price_path` (keep `price_move`) | drop `trigger_debug` |
| T2 | 1 to 3 m | 1h bars | stub only | drop `article_ids` (sources keep the links) | unchanged |
| T3 | 3 to 6 m | 1d bars | stub only | non-alerted events: drop `summary_detail` | drop `delivered`, keep message/url |
| T4 | 6 to 12 m | 1d bars | stub only | all events: drop `summary_detail`; cap `sources` at 10 kept by outlet rank, the rest move to their article stubs (no link lost) | stub |
| T5 | 12 m + | 1d bars forever | stub forever | stub forever | stub forever |

Article stub = `{ _id, url, headline, one_line, outlet, tickers, published_at, event_id, tier }`. Event stub = `{ _id, tickers, news_type, weight, first_seen, headline, one_line, sources[{url, headline, outlet}], price_move, alerted, tier }`. Alert stub = `{ _id, event_id, symbol, kind, created_at, message, url, tier }`.

Invariant (tested): for every article, event and alert, `url` (or `sources[].url`), `headline` and `one_line` exist at every tier.

### 4.2 Price bar lifetimes (`expire_at`)

| Resolution | Built from | Built when | `expire_at` |
|---|---|---|---|
| 1m | ticks | every minute (or each retention run, last 2 h window) | `t + 14 d` |
| 5m | 1m bars | each run, any 5m bucket older than 10 min that is not final | `t + 31 d` |
| 1h | 5m bars | each run | `t + 92 d` |
| 1d | 1h bars (or provider daily close as truth) | after each session close (20:00 ET) | none (forever) |

Each coarser bar is built from the next finer one well before the finer one expires (finer lifetimes are always longer than the build delay), so no gap appears. 1d bars for 5 symbols are around 100 KB per year.

### 4.3 Job

`RetentionJob.run(now: datetime)` runs every 15 minutes in the engine scheduler (and once at startup for D-10 catch-up). Steps, each idempotent:

1. `rollup(res="1m", since=now-2h)`: read ticks, compute OHLCV in Python, `upsert_bars` (bulk, replace by `_id`).
2. `rollup(res="5m" / "1h" / "1d")` over a trailing window (for example last 2 days for 5m and 1h, last 7 days for 1d). Recomputing a window is cheap and fixes late data.
3. `compact(collection, from_tier, to_tier, older_than)` for articles, events, alerts in age order: one `update_many({tier: k, <date>: {$lt: cutoff}}, {$unset: {...}, $set: {tier: k+1}})` per step. On Mongo that is 1 round trip per step, far under the 100 ops/s cap.
4. Record `{started_at, finished_at, counts}` in `retention_runs`.

TTL does the deleting (ticks, bars, digests, run logs). The job never deletes articles, events or alerts. If the job is down for days, tiers simply lag; nothing is lost except that ticks expire after 14 days (1m bars built from them survive because step 1 runs at startup and every 15 minutes).

Optional Mongo-native variant for step 1 (same output, server side):

```js
db.price_ticks.aggregate([
  { $match: { ts: { $gte: since } } },
  { $group: {
      _id: { s: "$meta.symbol", t: { $dateTrunc: { date: "$ts", unit: "minute", binSize: 1 } } },
      o: { $first: "$price" }, h: { $max: "$price" }, l: { $min: "$price" },
      c: { $last: "$price" }, v: { $sum: "$volume" }, n: { $sum: 1 } } },
  { $project: { symbol: "$_id.s", res: "1m", t: "$_id.t", o: 1, h: 1, l: 1, c: 1, v: 1, n: 1,
                expire_at: { $dateAdd: { startDate: "$_id.t", unit: "day", amount: 14 } } } },
  { $set: { _id: { $concat: ["$symbol", "|1m|", { $dateToString: { date: "$t" } }] } } },
  { $merge: { into: "price_bars", on: "_id", whenMatched: "replace", whenNotMatched: "insert" } }
])
```

Note `$first`/`$last` need a `$sort: { ts: 1 }` before `$group`. Recommendation: ship the Python version first (one code path), add this only if profiling ever shows a need.

## 5. Storage budget (worst case, uncompressed)

| Item | Assumption | 12 month size |
|---|---|---|
| ticks | 5 symbols, 1 poll / 15 s over 16 h extended day, ~120 B each, 14 d window | ~40 MB steady |
| 1m bars | 5 x 960/day x ~200 B, 14 d | ~13 MB steady |
| 5m / 1h bars | 31 d / 92 d windows | ~6 MB |
| 1d bars | forever | <1 MB |
| articles T0 | ~200/day x ~3 KB (+1.5 KB embedding at 384 float32) | ~13 MB steady |
| article stubs | ~200/day x ~450 B x 365 | ~33 MB / year |
| events + alerts | ~50 events/day x ~1.5 KB, stubs smaller | ~15 MB / year |
| indexes | rough 30 % overhead | ~35 MB |
| Total | | ~120 to 160 MB after year 1 |

Fits M0 (512 MB) for 2 to 3 years. Biggest lever if tight: longer tick poll interval, or embeddings dropped at 3 days instead of 14 (dedupe only needs the last ~48 h).

## 6. Storage abstraction (repository interface)

Goal: the engine depends only on a `Store` protocol. Two implementations: `MongoStore` (PyMongo async) and `InMemoryStore` (dicts + lists). Tests and the cloud build box use `InMemoryStore`; Danny's laptop uses `MongoStore` via config (`storage.backend: memory | mongo`, `MONGODB_URI` from env).

```python
from typing import Protocol, Sequence
from datetime import datetime

class PriceRepo(Protocol):
    async def add_ticks(self, ticks: Sequence[Tick]) -> None: ...
    async def ticks(self, symbol: str, start: datetime, end: datetime) -> list[Tick]: ...
    async def upsert_bars(self, bars: Sequence[Bar]) -> None: ...
    async def bars(self, symbol: str, res: Res, start: datetime, end: datetime) -> list[Bar]: ...
    async def set_latest(self, snap: PriceSnapshot) -> None: ...
    async def latest(self, symbol: str) -> PriceSnapshot | None: ...

class NewsRepo(Protocol):
    async def upsert_article(self, a: Article) -> bool: ...          # True if new
    async def recent_articles(self, ticker: str, since: datetime) -> list[Article]: ...
    async def similar_articles(self, embedding: list[float], ticker: str,
                               since: datetime, k: int = 5) -> list[tuple[Article, float]]: ...
    async def upsert_event(self, e: Event) -> None: ...
    async def open_events(self, ticker: str, since: datetime) -> list[Event]: ...
    async def get_event(self, event_id: str) -> Event | None: ...

class AlertRepo(Protocol):
    async def add_alert(self, a: Alert) -> bool: ...                 # False if event already alerted
    async def alerts(self, since: datetime, symbol: str | None = None) -> list[Alert]: ...
    async def add_digest(self, d: Digest) -> None: ...
    async def latest_digest(self) -> Digest | None: ...

class StateRepo(Protocol):
    async def get_ingest_state(self, key: str) -> IngestState | None: ...
    async def set_ingest_state(self, s: IngestState) -> None: ...

class RetentionRepo(Protocol):
    async def compact(self, kind: str, from_tier: int, to_tier: int,
                      older_than: datetime, unset_fields: Sequence[str]) -> int: ...
    async def expire(self, now: datetime) -> int: ...   # InMemory: emulates TTL. Mongo: no-op (server TTL)

class Store(PriceRepo, NewsRepo, AlertRepo, StateRepo, RetentionRepo, Protocol):
    async def init(self) -> None: ...    # Mongo: create collections, indexes, validators (idempotent)
    async def close(self) -> None: ...
```

Design rules:

- Domain objects are Pydantic models; repos take and return models, never raw dicts. Mapping to BSON lives only in `MongoStore`.
- No clock inside stores. Every time-dependent call takes `now` / `since` explicitly, so tests can fast-forward 12 months in milliseconds.
- Tier field lists (`unset_fields` per step) live in one Python table shared by both stores, so the forever-fields invariant is enforced once.
- `similar_articles`: `MongoStore` uses `$vectorSearch` when the index exists, else falls back to loading recent embeddings for that ticker and computing cosine in Python (a few hundred vectors). `InMemoryStore` always does the Python path. Same results contract.
- `MongoStore` must never block the engine when Atlas is unreachable (D-02 / D-05): wrap writes in a small bounded queue with retry, and serve reads of `latest` from an in-process cache.
- One shared contract test module (`tests/contract/test_store_contract.py`) parametrised over backends: `memory` always; `mongo` only if `MONGODB_URI` is set (skipped on the cloud box). Danny runs it locally against `mongodb/mongodb-atlas-local` or Atlas.
- `MongoStore` unit tests on the cloud box: assert the exact filters / pipelines it builds using a thin fake collection object (record calls), not mongomock.

## 7. Recommendations for the planner (short list)

1. `pymongo>=4.13,<5`, `AsyncMongoClient` created in FastAPI lifespan. No Motor, no mongomock-motor.
2. Collections and indexes as in sections 2 and 3, created idempotently by `MongoStore.init()`.
3. `price_ticks` is the only time series collection. Everything else is normal so `$merge`, unique indexes, validation and `$unset` compaction work.
4. Retention job with injected `now`, tiers as in 4.1, rollups in Python.
5. `InMemoryStore` + contract tests are the D-23 stand-in.
6. Use 1 of M0's 3 search index slots for `articles_embedding`; keep the Python fallback.
7. `$jsonSchema` (action `error`, level `moderate`) only on forever fields of `articles`, `events`, `alerts`.

## 8. Open questions / not verified

- Whether M0's 512 MB counts time series measurements compressed or uncompressed (budget assumes uncompressed).
- Exact MongoDB docs wording on time series deletes in 7.0+ (only community threads found). Not needed by this design.
- The MongoDB manual page for granularity / bucketing (`timeseries-bucketing`) could not be fetched in this session; the spans above come from the automatic removal page instead.

## Sources

- https://www.mongodb.com/docs/manual/core/timeseries/timeseries-limitations/
- https://www.mongodb.com/docs/manual/core/timeseries/timeseries-automatic-removal/
- https://www.mongodb.com/docs/manual/core/index-ttl/
- https://www.mongodb.com/docs/v8.2/core/timeseries/timeseries-build-materialized-views/
- https://www.mongodb.com/docs/v7.0/reference/operator/aggregation/setWindowFields/
- https://www.mongodb.com/docs/atlas/reference/free-shared-limitations/
- https://www.mongodb.com/docs/atlas/reference/flex-limitations/
- https://www.mongodb.com/docs/vector-search/deployment/compatibility-limitations.md
- https://www.mongodb.com/docs/languages/python/pymongo-driver/current/motor-async-migration/
- https://pymongo.readthedocs.io/en/4.14.1/changelog.html
- https://github.com/mongodb/motor
- https://www.mongodb.com/docs/v8.2/core/schema-validation/handle-invalid-documents/
- https://github.com/mongomock/mongomock/blob/develop/README.rst
- https://pypi.org/project/mongomock-motor/
- https://hub.docker.com/r/mongodb/mongodb-atlas-local
- https://www.mongodb.com/community/forums/t/time-series-collection-limitation-still-present-in-version-7-0/237646
- https://www.mongodb.com/community/forums/t/using-deletemany-with-time-series/270798
