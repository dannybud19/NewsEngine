# NewsEngine architecture

Status: Phase 2 output (planner), revised 17 Dec 2026 after consultant review 2. Sources: docs/VISION.md, docs/DECISIONS.md (D-01..D-23, O-01..O-48; revision rows win over earlier rows), research/01..09, consultant reviews issue #10 and issue #11.

This document says what the system is made of and why. docs/BUILD_PLAN.md says in which order it is built.

Reading guide: every component lists the decision IDs it implements in square brackets, for example `[D-06, O-24]`. Section 19 is the full component to decision map.

---

## 0. The engine on one page

```
 FREE DATA SOURCES                 THE BRAIN (one Python process, one asyncio loop)                OUTPUTS
 ---------------------             -------------------------------------------------------         -----------------
 Finnhub /quote      --+
 Alpaca snapshots    --+--> price  ---> PriceBook -----------------------------+
 yfinance (ext hrs)  --+    chain       (latest, pinned ref close, freshness)  |
                                                                               v
                                                                         +-----------+     +-----------+
 SEC EDGAR 8-K/4     --+                                                 |  Decider  |---->|  Gates    |
 Company IR RSS      --+--> news --> normalise --> classify --> cluster -->| (score,   |     | (ladder,  |
 Finnhub news        --+    fan-in   relevance     (rules)      (stories) | tiers)    |     | cooldown, |
 Massive / Yahoo RSS --+                                                 +-----------+     | quiet hrs)|
 Google News RSS     ----- on demand: count outlets -------------------------^             +-----+-----+
                                                                                                 |
                                                   +---------------------------------------------+
                                                   v
                                          AlertComposer: numbers from code,          FastAPI 127.0.0.1:8787
                                          reason from Claude (or headline) ---+-->   REST: /state /alerts /digest
                                                                              |      SSE:  /stream (Last-Event-ID)
                                          EventBus (seq ids, never blocks) ---+-->   Terminal feed (SSE client)
                                                                              |
                                          Store (memory | Mongo via SQLite outbox), snapshot, retention
```

One phrase from VISION: a filter for your attention. The data is cheap; the Decider and the Gates are the product.

---

## 1. Principles that shape every module

| # | Principle | Where it shows up | Decisions |
|---|---|---|---|
| P1 | Never blank, slightly stale beats broken | Every view carries `as_of`, `stale`, `age_s`, `provider`; snapshot loaded before first poll; outages serve cached state | D-02, D-04, D-05, O-32 |
| P2 | No wall-clock reads in core code | One injected `Clock` (including timeouts via `Clock.wait_for`); ruff and a grep test ban `datetime.now`, `time.time`, `asyncio.sleep`, `asyncio.wait_for`, `asyncio.timeout`, `loop.time`, `call_later` outside `clock.py` | O-06, O-30, O-38 |
| P3 | Offline first | Every external thing is behind a Protocol with a fake: providers, store, summariser, embedder, clock | D-23, O-12, O-19 |
| P4 | Numbers come from code, words from Claude | Alert text is a template filled by code; Claude only fills the "reason" slot and is validated | O-02, research 07 |
| P5 | Publishing never waits on slow things | Bus never awaits Mongo or Claude; alerts ship with a fallback reason and are patched later | O-25, O-28, research 07 section 7 |
| P6 | Deterministic | Sorted inputs, seeded jitter, tie counters, cached summaries; same day replayed twice gives identical bytes | D-14, O-06 |
| P7 | One definition per concept | One `taxonomy.py`, one `count_outlets()`, one reference price rule, one tier field table | O-23, O-24, O-12 |
| P8 | Secrets only in env | `SecretStr` settings, scrubbed recordings (keys and the `SEC_USER_AGENT` header), `.env.example`, detect-secrets pre-commit | D-09, O-32, O-45 |

---

## 2. Module layout

Python 3.12+, `src/` layout, package `newsengine`. Phase numbers say which build phase creates the file (see BUILD_PLAN.md; phases P6, P8 and P9 are split into a/b per O-44).

```
newsengine/                                  repo root
  pyproject.toml  Makefile  config.toml  .env.example  .pre-commit-config.yaml
  Dockerfile  docker-compose.yml  .dockerignore                        (P8b)
  src/newsengine/
    __init__.py
    __main__.py              python -m newsengine  -> cli.main()                (P8a)
    cli.py                   serve | check-config (P8a); feed (P8b); replay (P9a); init-db (P9b)
    config.py                Settings (pydantic-settings), TOML + .env sources   (P1)
    clock.py                 Clock (now, sleep, wait_for), SystemClock, FakeClock, sleep_until() (P1)
    logging.py               structlog setup, secret masking                     (P1)
    models.py                all domain models (pydantic v2), Alert.dedupe_key   (P1)
    taxonomy.py              EventType enum + specs, source tiers, 8-K map       (P1)
    localdb.py               SQLite helper (journal_mode=WAL): quota, bus log, outbox (P2)
    market/
      calendar.py            MarketCalendar (pandas_market_calendars wrapper)    (P2)
      sessions.py            session_at(), extended windows, early-close rules   (P2)
      quiet.py               QuietHours = interrupt window (Europe/London), work-start detection (P2)
    reliability/
      errors.py              ProviderError, TransientError, RateLimited, AuthError, BadData, StaleData, Offline (P2)
      breaker.py             CircuitBreaker (own, ~60 lines)                     (P2)
      limiter.py             ProviderLimiter (aiolimiter live, pass-through under FakeClock) + QuotaCounter (P2)
      retry.py               tenacity policy on the Clock (sleep=clock.sleep, clock-based stop) (P2)
      netgate.py             NetworkGate: all providers failing at once = offline, breakers untouched (P2)
      chain.py               FailoverChain (ordered, breaker, quota, stale, sticky 5 min, network gate) (P2)
    scheduling.py            Cadence (per session), next_due(), run_periodic()   (P2)
    recording/
      recorder.py            httpx response hook -> JSONL per provider per UTC day, secrets + User-Agent scrubbed (P2)
      replay.py              ReplayTransport: httpx transport answering from recordings by clock time (P2)
    providers/
      base.py                PriceProvider, NewsProvider, OutletEnricher Protocols, Capability (P3)
      http.py                httpx client factory (timeouts, User-Agent, recorder hook) (P3)
      price/finnhub.py  alpaca.py  yfinance.py                                   (P3)
      news/finnhub.py  edgar.py  ir_rss.py  massive.py  yahoo_rss.py  google_news.py (P4)
    prices/
      service.py             PriceService: chain call, cross-check, disagreement flag (P3)
      book.py                PriceBook: latest, pinned session reference close, move_day, price_at(), confirm counters, freshness (P3)
      poller.py              PricePoller (session cadence 04:00 to 20:00 ET)      (P3)
      rollup.py              ticks -> 1m -> 5m -> 1h -> 1d bars (pure Python)     (P3)
    news/
      normalise.py           canonical URL, title norm + flags, timestamp clamp, snippet trim (P4)
      relevance.py           alias map relevance gate, roundup detection          (P4)
      outlets.py             outlet_key(), count_outlets(), corroboration()  (the one definition) (P4)
      poller.py              NewsPoller: primaries always + top-2 media fan-in    (P4)
    classify/
      rules.py               regex rule classifier -> (EventType, confidence, flags) (P5)
    cluster/
      embedder.py            Embedder Protocol, HashingEmbedder, MiniLM, FixtureEmbedder (P5)
      shingles.py            word shingles, Jaccard                               (P5)
      guards.py              hard merge guards (type, period, money, direction, counterparty) (P5)
      clusterer.py           3-layer online clusterer, per ticker, 24 h / 72 h windows (P5)
    scoring/
      candidates.py          AlertCandidate (shared by both halves of the decider)  (P6a)
      decide.py              decision table: price rows (P6a), news rows P1/critical/P3 (P6b)
      gates.py               AlertGates: hold + peer check, market-wide, ladder, cooldown, budget with exemptions,
                             interrupt window, one-per-story, digest-upgrade rule, dedupe_key   (P6a)
      split_guard.py         >=40% / split-ratio hold until confirmed             (P6a)
      score.py               news_score N, heavy, critical, novelty, velocity V   (P6b)
      enrich.py              on-demand outlet enrichment trigger (Google News RSS) (P6b)
    digest/
      builder.py             "while you were away" digest from stored Alert rows, ranking, delivery timing (P6b)
    summarise/
      base.py                Summariser Protocol, SummaryRequest, SummaryResult   (P7)
      prompt.py              system prompt, user template, JSON schema            (P7)
      guard.py               post-validation (ids, numbers, length, direction)    (P7)
      budget.py              $/day, $/month, calls/day, per-story caps            (P7)
      claude.py              ClaudeSummariser (AsyncAnthropic, injectable client) (P7)
      fallback.py            HeadlineFallbackSummariser                           (P7)
      fake.py                FakeSummariser (scripted failure modes)              (P7)
      cache.py               per-story cache + CachedSummariser for replay        (P7)
      second_opinion.py      off by default: Claude on unclear news, bounded effects [O-96]
    alerts/
      composer.py            AlertComposer: template numbers + reason slot, "unconfirmed" label, patch on late summary (P7)
    bus/
      bus.py                 EventBus, Subscriber, BusEvent (seq ids)             (P7)
      log.py                 EventLog Protocol, MemoryEventLog, SqliteEventLog    (P7)
    store/
      base.py                Store Protocol (+ sub-protocols)                     (P1)
      memory.py              InMemoryStore                                        (P1)
      snapshot.py            atomic JSON snapshot of last-known state             (P8a)
      mongo.py               MongoStore (PyMongo AsyncMongoClient)                (P9b)
      durable.py             DurableStore: hot cache + SQLite outbox -> MongoStore drain (P9b)
    engine/
      pipeline.py            Engine: wires everything, handles price and news ticks (P8a)
      supervisor.py          supervised tasks, restart with backoff               (P8a)
      wake.py                heartbeat, WakeEvent                                 (P8a)
      backfill.py            watermarks, gap backfill, digest-on-wake             (P8a)
      retention.py           tier table T0..T5, RetentionJob (moved here from store/, O-38) (P9b)
    api/
      app.py                 create_app(...), lifespan starts Engine              (P8a)
      schemas.py             response models                                      (P8a)
      views.py               read models built from Store + PriceBook             (P8a)
      routes.py              REST endpoints                                       (P8a)
      stream.py              /stream SSE with Last-Event-ID resume                (P8b)
    feed/
      __main__.py  render.py terminal feed (httpx-sse + rich)                     (P8b)
    replay/
      runner.py              run one day / range with FakeClock + ReplayTransport (P9a)
      labels.py  metrics.py  compare.py (two configs, one table)                  (P9a)
  tests/
    conftest.py  fakes/  fixtures/recorded/<provider>/*.jsonl  fixtures/golden/
    unit/  contract/  providers/  api/  replay/  integration/
  scripts/
    gen_embedding_fixtures.py   create_vector_index.py                            (P5, P9b)
```

### 2.1 Dependency layers (imports only point down)

```
  +---------------------------------------------------------------+
  | cli, __main__, api (with api/ui), feed, replay, golive         |  entry points
  +---------------------------------------------------------------+
  | engine (pipeline, supervisor, wake, backfill, retention)       |  wiring + maintenance
  +---------------------------------------------------------------+
  | alerts, summarise, digest, scoring, bus                        |  decisions + output
  +---------------------------------------------------------------+
  | cluster, classify, news, prices                                |  understanding
  +---------------------------------------------------------------+
  | providers, recording, reliability, scheduling, market          |  ingestion kit
  +---------------------------------------------------------------+
  | store (with store/local.py), localdb, lock                     |  persistence
  +---------------------------------------------------------------+
  | models, taxonomy, config, clock, logging, wording              |  foundation (no I/O)
  +---------------------------------------------------------------+
```

A test in P1 (`tests/unit/test_layering.py`) walks the AST of `src/newsengine` and fails if a lower layer imports a higher one. `lock` holds one engine per state folder; `golive` is `doctor`, `setup` and `service` (O-90). The menu bar script is `scripts/mac/newsengine.5s.py`, on its own because the Mac's Python runs it. Retention lives in `engine/` because it needs `market/calendar` and `prices/rollup`; in `store/` it would break this test when it lands (O-38, consultant P1-E).

### 2.2 Dependencies

| Package | Why | Phase |
|---|---|---|
| pydantic >=2.9, pydantic-settings >=2.6 | models, config | P1 |
| structlog | JSON logs | P1 |
| numpy | similarity, hashing embedder | P1 |
| httpx | all HTTP | P3 |
| aiolimiter 1.3, tenacity | rate limits (live only; bypassed under FakeClock), retries on the Clock [O-08, O-26, O-38, O-46] | P2 |
| pandas_market_calendars >=5.7, tzdata | NYSE calendar, kept for holiday correctness [O-10, O-46] | P2 |
| feedparser | RSS/Atom (IR, Yahoo, EDGAR, Google News) | P4 |
| anthropic >=2.22 | summariser [O-02] | P7 |
| fastapi >=0.135 (native SSE), uvicorn | API [O-05] | P8a |
| httpx-sse, rich | terminal feed | P8b |
| pymongo >=4.13,<5 | MongoStore [O-11] | P9b |
| Optional extra `ml`: sentence-transformers; extra `yahoo`: yfinance | embeddings, extended-hours fallback | P5, P3 |
| Dev: pytest, pytest-asyncio >=1.5, respx, hypothesis (property tests only), pytest-socket, asgi-lifespan, ruff, mypy, detect-secrets | offline tests | P1 |

No Motor, no mongomock, no APScheduler, no breaker library (research 05, 06). Cut from the MVP by O-46: Twelve Data, GDELT, the earnings-calendar adapter, the potion/Model2Vec embedder, the hypothesis bus state machine and the launchd script (back since O-90 as `newsengine service`).

---

## 3. Data flow

### 3.1 Live loop

```
 every poll (cadence by session, jittered with seeded RNG)
 ===========================================================================================

 PRICE PATH                                              NEWS PATH
 ----------                                              ---------
 PricePoller.tick(now)                                   NewsPoller.tick(now)
   |                                                       |  primaries: EDGAR atom (8-K, 4), IR RSS   (always)
   v                                                       |  media:     top 2 healthy of [finnhub_news,
 FailoverChain[price].call(get_quotes)                     |             massive_news, yahoo_rss]        [O-26, O-34]
   |  breaker / quota / limiter / stale check              v
   |  sticky on fallback for 5 min                       normalise(): canonical URL, title_norm + flags,
   v                                                       outlet_key, clamp future ts (>5 min rejected),
 PriceService                                              snippet only, no body                   [O-32]
   |  cross-check 2nd source when available                |
   |  disagreement > 0.5 pp -> confidence=low   [O-26]     v
   v                                                     relevance gate (alias map, roundup >= 3 tickers) [O-23, O-32]
 PriceBook.update(quote)                                   |
   |  move_day vs session reference close, pinned          v
   |  once per session day [O-24, O-39]                  exact dedupe (provider id, url_key, title_key)
   |  confirm counter (2 polls), freshness                 |
   v                                                       v
 Store.add_ticks, set_latest  (async, outbox)            classify (rules) -> EventType, confidence
   |                                                       |
   |                                                       v
   |                                                     Clusterer.assign(): layer 1 exact, layer 2 Jaccard >= 0.80,
   |                                                       layer 3a singleton type rule, 3b Store.similar() [O-17, O-22]
   |                                                       |
   |                                                       v
   |                                                     count_outlets(story) -> W, V, tier1 count, has_primary [O-23]
   |                                                     corroboration(story) -> confirmed | single_source [O-38]
   |                                                     story.first_seen_price = PriceBook.price_at(first_seen) [O-35]
   |                                                       |
   +---------------------------+---------------------------+
                               v
                    Decider.evaluate(ticker, now)          (also re-run on every price tick)
                       news score N per active story
                       early bar: move_since_news >= 1.5% [O-35]; ladder: move_day 4/7/10 [O-24]
                       decision table P1..P4               [D-06, D-07, D-08, O-13, O-14/O-33, O-15, O-16]
                               |
                               v
                    AlertGates.apply(candidate)            split guard, price_only hold 1 confirm poll +
                               |                           peer check (3+ = one market_wide) [O-40],
                               |                           one per story + digest-upgrade rule [O-41],
                               |                           interrupt window [D-17, O-47], cooldown, ladder
                               |                           re-arm < 3%, 2/h 6/day (ladder >= 7% and
                               |                           critical exempt from 2/h) [O-13, O-24, O-40]
                               v
               +--------------+---------------+-----------------------+
               |                              |                       |
        tier INTERRUPT / DIGEST_PRIORITY   tier DIGEST             tier AMBIENT
               |                              |                       |
               v                              v                       v
        AlertComposer                      stored as an Alert row  Story only (visible in
          numbers from PriceBook           (no push; Claude only    /stories, no Alert row)
          reason: Summariser, 8 s deadline  if it becomes a digest
          via Clock.wait_for, or fallback   headline) [O-28, O-38]
          headline / template [O-02, O-03, O-28, O-38]
               |
               v
        Store.add_alert (False = dedupe_key exists -> stop) -> EventBus.publish("alert" | "alert_deferred")  [O-05, O-25, O-38]
               |                                    |
               v                                    v
        SSE /stream (Last-Event-ID)          SqliteEventLog (durable seq)
        terminal feed
```

### 3.2 Sleep, wake and restart

```
 heartbeat every 5 s: d_wall - d_mono > 30 s  OR  d_wall > tick + 30 s   -> WakeEvent       [O-09, D-10]
                                   |
 process start --------------------+
                                   v
   1. load state/last_known.json (API is usable immediately)                          [O-25, D-02]
   2. rebuild gate state (ladder levels, one-per-story, budgets) from TODAY's stored
      Alert rows, not only from the snapshot (a crash between publish and snapshot
      must not re-alert)                                                               [O-38, O-41]
   3. network gate: probe with backoff up to 2 min (not counted against breakers)     [O-43]
   4. backfill [watermark, now] per stream, capped at 72 h, through the limiters
        prices: bars from first provider with Capability.BARS (alpaca, yfinance)
        news:   since=watermark per provider (Massive is the deep backfill source)
   5. run the Decider over backfilled data in time order with tag is_backfill=True
        -> results go to the digest, never live interrupts
   6. judge CURRENT state live once: a move still ongoing at wake can interrupt, but only
      if it was not already alerted before the sleep (same dedupe_key -> nothing)      [O-09, O-41]
   7. build and publish the "while you were away" digest                              [D-10, O-32]
   8. resume normal polling

 The same network gate also runs mid-session: if every provider in every chain fails in
 the same cycle with connect errors, the engine is "offline": breakers are not touched,
 a probe runs every 10 s, and polling resumes on the first good probe              [O-43]
```

### 3.3 Digest timing

```
  interrupt window = UK work hours, default Mon-Fri 09:00-18:00 Europe/London, whatever
  the US session is doing; everything outside it goes to the digest      [D-17, O-47, flagged]
  ------------------------------------------------------------------------------------------
  17:59 UK  work                       | 18:00 .......... quiet ............ 09:00 | work
                                       |  INTERRUPT -> DIGEST_PRIORITY (deferred)  |
                                       |  earnings/halts sorted to the top [O-01]  |
                                       |                                           v
                                       |                           digest delivered at first tick
                                       |                           inside work hours  [O-32]
  also delivered: on wake and on restart if anything was deferred or backfilled since the last digest

  carry-over rule: a story already delivered in a digest cannot later become an INTERRUPT
  unless its move grows by one more ladder step (stops "digest + interrupt in the same
  minute" at 09:00 UK = 04:00 ET, when the ladder resets)                            [O-41]
```

With the O-47 reading, only roughly 14:30 to 18:00 UK of the US regular session can interrupt; US evening trading and all after-hours earnings land in the 09:00 digest. This is flagged for Danny (BUILD_PLAN checklist E).

---

## 4. Foundation: config, clock, models, taxonomy

### 4.1 Config  [D-09, O-32, research 06 section 10]

- `config.py`: `Settings(BaseSettings)` with `SettingsConfigDict(env_prefix="NE_", env_nested_delimiter="__", env_file=".env", extra="forbid")`.
- Sources in priority order: init kwargs > env vars > `.env` > `config.toml` (via `TomlConfigSettingsSource` in `settings_customise_sources`) > defaults.
- Secrets are `SecretStr` and read from standard unprefixed names using `validation_alias` (so Danny can paste keys without learning a prefix). Missing secret = that provider or the summariser is disabled with one startup log line, never a crash (D-02).
- `newsengine check-config` prints the effective config with secrets masked and exits non-zero on validation errors.
- Tests never read Danny's real `.env`: they build `Settings(_env_file=None)` with a cleared environment (monkeypatch), so his overrides cannot break the default checks (O-38, consultant P1-G). A `.env` holding the unprefixed secrets plus an unrelated key must still load under `extra="forbid"`.

`.env.example` (committed, empty values):

```dotenv
# price
FINNHUB_API_KEY=
ALPACA_API_KEY_ID=
ALPACA_API_SECRET_KEY=
# news
MASSIVE_API_KEY=
SEC_USER_AGENT="NewsEngine your-name your-email@example.com"   # treated as a secret: scrubbed from recordings (O-45)
# summariser
ANTHROPIC_API_KEY=
# storage (leave empty to run on the in-memory store)
MONGODB_URI=
# optional non-secret overrides, nested with __
# NE_STORAGE__BACKEND=mongo
# NE_API__HOST=0.0.0.0
```

`config.toml` sections and defaults (all overridable):

| Section | Key defaults | Decisions |
|---|---|---|
| `[app]` | `state_dir="state"`, `recordings_dir="data/recordings"`, `record=true`, `seed=17` | D-14, O-06 |
| `[[tickers]]` | NVDA, AAPL, MSFT, GOOGL, AMZN with `company`, `cik`, `aliases`, `ir_feeds`. GOOGL aliases `["GOOG", "Alphabet", "Google", "YouTube"]` | D-01, O-32 |
| `[market]` | `pre="04:00"`, `regular` from calendar, `post_end="20:00"`, `early_close_post_end="17:00"`, `tz="America/New_York"` | D-16, O-10 |
| `[quiet_hours]` (the interrupt window) | `tz="Europe/London"`, `work_days=[1..5]`, `start="09:00"`, `end="18:00"`; applies whatever the US session | D-17, O-47 |
| `[price]` | `trigger_pct=4.0`, `early_bar_pct=1.5` (on `move_since_news`), `move_since_news_window_min=60`, `digest_pct=2.5`, `ladder=[4,7,10]`, `rearm_below_pct=3.0`, `confirm_polls=2`, `price_only_hold_polls=1`, `extended_price_multiplier=1.0`, `disagreement_pp=0.5`, `split_guard_pct=40`, `market_wide_min_tickers=3`, `market_wide_window_min=10`, `market_wide_peer_frac=0.75` | D-06, D-08, O-13, O-24, O-26, O-32, O-35, O-40 |
| `[scoring]` | `heavy_news=55`, `digest_news=30`, `enrich_min_severity=7`, `enrich_min_score=40`, `critical_min_confidence=0.9`, `critical_min_tier1_outlets=2`, `velocity_window_min=30`, `velocity_k=2.0`, `relevance_min=60`, `roundup_min_tickers=3` | O-13, O-23, O-42 |
| `[alerts]` | `ticker_cooldown_min=60`, `max_interrupts_per_hour=2`, `max_interrupts_per_day=6`, `hourly_cap_exempt_ladder_pct=7`, `critical_news_interrupts=true`, `quiet_hours_breakthrough=[]`, `quiet_breakthrough_pct` unset | O-01, O-13, O-33, O-40 |
| `[providers.price]` | `chain=["finnhub","alpaca","yfinance"]`, cadences, limits at ~80% of free tier | O-20, O-26, O-46 |
| `[providers.news]` | `primaries=["edgar","ir_rss"]`, `media_chain=["finnhub_news","massive_news","yahoo_rss"]`, `fan_in=2`, `enrichers=["google_news"]` | O-34, O-26, O-46 |
| `[network]` | `offline_probe_interval_s=10`, `wake_probe_max_s=120` | O-09, O-43 |
| `[clustering]` | `embedder="minilm"` (falls back to `hashing` with a warning if the extra is missing), thresholds per embedder, windows 24 h / 72 h, `syndicated_jaccard=0.80` | O-17, O-19, O-31, O-46 |
| `[summariser]` | `model="claude-sonnet-5-5"`, `effort="low"`, `max_tokens=400`, `timeout_s=30`, `pipeline_deadline_s=8`, `max_articles=8`, `max_words=25`, `daily_budget_usd=0.50`, `monthly_budget_usd=8.0`, `max_calls_per_day=30`, `max_per_story_per_day=3` | D-13, O-02, O-03, O-28 |
| `[storage]` | `backend="memory"` or `"mongo"`, `db="newsengine"`, `snapshot_interval_s=30` | D-11, O-12, O-25 |
| `[api]` | `host="127.0.0.1"`, `port=8787` | D-15, O-05, O-29 |
| `[retention]` | `interval_min=15` | D-12 |
| `[corporate_actions]` | list of `{ticker, date, ratio}` manual split overrides | O-32 |

### 4.2 Clock  [O-06, O-07, O-30]

```python
class Clock(Protocol):
    def now(self) -> datetime: ...            # tz-aware UTC
    def wall(self) -> float: ...              # epoch seconds (wake detector only)
    def mono(self) -> float: ...              # monotonic seconds (wake detector only)
    async def sleep(self, seconds: float) -> None: ...   # primitive, callers never pass > 5 s
    async def wait_for(self, aw: Awaitable[T], timeout: float) -> T: ...
        # clock-driven timeout: races aw against this clock's own sleeper; on expiry cancels aw
        # and raises TimeoutError. Under FakeClock it fires when the fake time passes the deadline,
        # so "ship the fallback at 8 s" is deterministic (O-38, consultant P1-A)

async def sleep_until(clock: Clock, t: datetime, max_chunk: float = 5.0) -> None:
    """The ONLY way to wait for a time. Re-checks clock.now() after every <=5 s chunk,
    so a laptop that slept fires due work within 5 s of waking (macOS monotonic issue)."""
```

| Implementation | Use | Behaviour |
|---|---|---|
| `SystemClock` | live | `now()` = `datetime.now(UTC)` (the only allowed call site), `sleep()` = `asyncio.sleep`, `wait_for()` = `asyncio.wait_for` |
| `FakeClock` | tests and replay | `advance(seconds, sleep_gap=False)` moves both clocks and resolves due sleepers in (time, tie-counter) order; `advance(..., sleep_gap=True)` moves wall only, simulating laptop sleep; `run_until(t)` is the discrete-event driver for replay (jump to next sleeper when all tasks idle) |

O-30 is honoured because chunking lives in `sleep_until()`, which both clocks go through. Ruff rule TID251 plus the grep test `test_no_wallclock` ban `datetime.datetime.now`, `datetime.datetime.utcnow`, `time.time`, `time.monotonic`, `asyncio.sleep`, `asyncio.wait_for`, `asyncio.timeout`, `loop.time` and `call_later` everywhere except `clock.py` and `feed/`. Ruff `DTZ` rules ban naive datetimes [O-32 G7].

Libraries that keep their own time are put on the Clock (O-38): tenacity gets `sleep=clock.sleep` and a stop condition that reads `clock.mono()`; `ProviderLimiter` uses aiolimiter only under `SystemClock` and is a pass-through under `FakeClock` (replay answers from disk, so no provider limit applies; quota counting still runs); the composer deadline uses `clock.wait_for`.

### 4.3 Models (pydantic v2, frozen where possible)  [O-12, O-24, O-32, O-35, O-38]

| Model | Key fields |
|---|---|
| `Session` enum | `PRE`, `REGULAR`, `POST`, `CLOSED` |
| `Freshness` enum | `FRESH`, `STALE`, `DEAD` |
| `Tier` enum | `INTERRUPT`, `DIGEST_PRIORITY`, `DIGEST`, `AMBIENT` |
| `AlertKind` enum | `price_only`, `news_and_move`, `early_move`, `critical_news`, `market_wide` |
| `ReferenceType` enum | `prev_regular_close` (ladder, market-wide, `move_day`) and `story_first_seen` (early bar, `move_since_news`) [O-24, O-35] |
| `Corroboration` enum | `confirmed` (a primary source, or 2+ distinct outlets) and `single_source` (one outlet, no primary; shown as "unconfirmed") [O-38] |
| `PriceQuote` | `ticker, price, prev_close, observed_at, fetched_at, source, session, is_extended, is_backfill` |
| `PriceTick` | `ts, symbol, source, price, volume, session` |
| `PriceBar` | `symbol, res (1m/5m/1h/1d), t, o, h, l, c, v, n, session, expire_at` |
| `LatestPrice` | `symbol, price, as_of, source, ref_price, ref_time, ref_source, move_day_pct, session, stale, freshness, age_s, confidence` (`ref_time` shown in `/state` so a stale reference is visible) |
| `NewsItem` | provider output: `provider, provider_id, url, headline, snippet, outlet_label, published_at, first_seen_at, tickers, source_kind, extra` |
| `Article` | stored: `id (sha1 url_key), canonical_url, provider_ids, outlet_id, source_kind, title, title_norm, flags, snippet, one_line, published_at, seen_at, tickers, relevance, event_type, type_confidence, story_ids{ticker: id}, syndicated_of, content_hash, versions, embedding, embedder, tier` |
| `Story` | clustered news for one ticker (research 04/05 call this "event"; renamed so it does not clash with bus events): `id, ticker, event_type, status, first_seen, first_seen_price, last_seen, seed_article_id, headline_article_id, article_ids, centroid, outlets, weighted_outlets_30m, tier1_outlets_30m, has_primary_source, corroboration, novelty, corrected, follows, alerted_tier, digested_at, digested_ladder_level, one_line, summary, summary_status, tier` |
| `Alert` | `id, dedupe_key, seq, tier, kind, priority, tickers, story_id, session_day, move_pct (= move_day), ref_price, reference_type, ref_time, move_since_news_pct, news_ref_price, news_ref_time, price, session, extended, confidence, corroboration, reason, reason_status, url, sources[{url, headline, outlet}], score, ladder_level, members (market_wide), deferred, hourly_cap_exempt, digest_id, gate_trace, created_at, updated_at, is_backfill, tier_retention`. One row per INTERRUPT, DIGEST_PRIORITY and DIGEST item: digest-tier items are Alert rows too, so the digest (and the O-16 earnings entry) is built only from stored alerts [O-38] |
| `Digest` | `id, created_at, window_from, window_to, reason (work_start/wake/restart), alert_ids, items (rendered from those Alert rows), tickers` |
| `IngestState` | `key, last_success, watermark, cursor, consecutive_failures, last_error` |
| `BusEvent` | `seq, type, ts, payload` |
| `ProviderStatus` | `name, kind, breaker, active, last_ok, consecutive_failures, quota_used, quota_left, sticky_until` |

All datetimes are tz-aware UTC; a validator rejects naive datetimes. Provider timestamps more than 5 min in the future are rejected at normalisation (logged), never clamped silently [O-32].

`Alert` validation: `ref_price`, `reference_type="prev_regular_close"` and `ref_time` are always required; `news_ref_price`, `news_ref_time` and `move_since_news_pct` are required when the alert has a `story_id` and a price (kinds `news_and_move`, `early_move`) [O-35, O-38].

`Alert.dedupe_key` (the last line of defence against duplicates after a restart, a backfill or a summary patch; unique in every store) [O-38, consultant P1-B]:

| Candidate comes from | `dedupe_key` |
|---|---|
| a ladder row (P2 price row: `price_only`, or `news_and_move` with a story attached) | `{kind}\|{tickers}\|ladder:{level}\|{direction}\|arm:{n}\|{session_day}` (O-51: `arm` counts re-arms below 3%, so a re-armed level can alert again) |
| a news row (P1 `news_and_move` / `early_move`, `critical_news`, story-based DIGEST / DIGEST_PRIORITY) | `{kind}\|{story_id}\|{tier}` (O-52: no day, so a story spanning after-hours into pre-market alerts once) |
| market-wide grouping | `market_wide\|mw\|{direction}\|{window_start}\|{session_day}` |

`session_day` is the NY trading date whose day starts at 04:00 ET (`MarketCalendar.session_day`). A story that already alerted through a news row and later crosses a ladder level is handled by the one-per-story gate (update, or a new push only for a higher ladder step), so the two key families cannot push the same event twice. `Store.add_alert` returns False when the key exists; the caller then does nothing (or sends `alert_updated` for an allowed update).

### 4.4 Taxonomy: the one definition  [O-23, research 03 section 2, research 04 section 5.4]

`taxonomy.py` is imported by the classifier, clusterer, scorer and summariser. Nothing else defines event types or outlet weights.

| `EventType` | S | Critical | Singleton (merge rule 3a) | Generic (no type-conflict guard) | 8-K item / form |
|---|---|---|---|---|---|
| `TAKEOVER_TARGET` | 10 | yes | yes | | |
| `GOV_ACTION` | 9 | yes | yes | | |
| `GUIDANCE` | 9 | yes | yes | | 7.01 when guidance wording |
| `EXEC_EXIT` | 8 | yes (CEO) | yes | | 5.02 with departure wording |
| `EARNINGS` | 8 | no (scheduled) | yes | | 2.02 |
| `MAJOR_LEGAL` | 7 | no | | | |
| `MA_ACQUIRER` | 6 | no | yes (needs same counterparty) | | 2.01 |
| `SECURITY_INCIDENT` | 6 | no | | | 1.05 |
| `EXEC_CHANGE_PLANNED` | 5 | no | | | 5.02 otherwise |
| `BIG_DEAL` | 5 | no | | | 1.01 |
| `CAPITAL_ACTION` | 4 | no | yes | | |
| `ANALYST` | 4 | no | | | |
| `PRODUCT` | 3 | no | | | |
| `LEGAL_MINOR` | 3 | no | | | |
| `INSIDER` | 1 | no | | | Form 4 |
| `PRICE_EXPLAINER` | 0 | no | | yes | |
| `OPINION` | 0 | no | | yes | |
| `OTHER` | 2 | no | | yes | 8.01 and others |

18 types (O-13 said 16; the count is 18, per consultant objection 2). Research 04's lowercase names map onto these: `earnings`->`EARNINGS`, `guidance`->`GUIDANCE`, `ceo_exit`/`cfo_exit`->`EXEC_EXIT`, `acquisition_target`->`TAKEOVER_TARGET`, `acquirer_deal`->`MA_ACQUIRER`, `regulatory_ban`->`GOV_ACTION`, `dividend_change`/`buyback`/`stock_split`->`CAPITAL_ACTION`, `index_change`->`OTHER`.

Source tiers and outlet weights (used only through `count_outlets()`):

| Tier | Velocity weight | Effect | Examples |
|---|---|---|---|
| 0 primary (`source_kind=filing/company/wire`) | **0** (O-23) | sets confidence 0.95; sets `has_primary_source` | SEC 8-K, company IR, PR Newswire, Business Wire, GlobeNewswire |
| 1 major newsroom | 1.0 | counts toward `tier1_outlets` | Reuters, Bloomberg, WSJ/Dow Jones, AP, CNBC, FT |
| 2 financial / tech press | 0.6 | | MarketWatch, Barron's, Investing.com, Fortune, Business Insider, TechCrunch, The Verge |
| 3 everything else, unknown domains | 0.25 | | Motley Fool, Zacks, Seeking Alpha contributors, law-firm releases |
| aggregator | 0 (never an outlet unless it is the original author) | | yahoo.com, finnhub.io, news.google.com, msn.com |

Constants: `VELOCITY_WINDOW = 30 min` (one window for scoring and clustering), `ROUNDUP_MIN_TICKERS = 3`. Tier tables and outlet aliases are defaults in `taxonomy.py`, overridable in config.

---

## 5. Market time  [O-10, D-16, D-17, research 06 section 9, research 08 rows 8, 9]

```python
class MarketCalendar(Protocol):
    def session_at(self, t: datetime) -> Session: ...
    def is_trading_day(self, d: date) -> bool: ...
    def regular_hours(self, d: date) -> tuple[datetime, datetime] | None: ...   # early close aware
    def extended_hours(self, d: date) -> tuple[datetime, datetime] | None: ...  # 04:00 to 20:00 ET, or to 17:00 on early-close days
    def previous_regular_close(self, t: datetime) -> datetime: ...              # the O-24 reference time
    def session_day(self, t: datetime) -> date: ...                              # day boundary at 04:00 ET (ladder and budget reset)

class QuietHours:
    def is_quiet(self, t: datetime) -> bool: ...
    def work_start_crossed(self, prev: datetime, now: datetime) -> bool: ...     # digest delivery trigger
```

- `PandasMarketCalendar` precomputes 400 days of XNYS schedule once (via `asyncio.to_thread` at startup), then answers from a dict; kept in the MVP for holiday correctness (O-46). `StaticCalendar` (hand-written 2026/2027 table from research 06) is the test double and the fallback if pandas fails to import.
- `QuietHours` is the interrupt window of O-47: UK work hours (default Mon-Fri 09:00-18:00 London) regardless of the US session. `is_quiet(t)` is True outside it.
- All market maths in `America/New_York`, quiet hours in `Europe/London`, storage in UTC. Required tests: 24 Dec 2026 early close, 25 Dec 2026, a weekend, DST weeks 14 to 28 Mar 2027 and 31 Oct to 7 Nov 2027, the switch Sundays.

---

## 6. Reliability kit  [O-08 as revised by O-26, O-43, D-02, D-05, research 06 sections 3 to 6]

```
  FailoverChain.call(op, need=Capability.QUOTE)

   config order: finnhub -> alpaca -> yfinance          (Twelve Data cut, O-46; D-05 still met)
         |
         v
   NetworkGate.offline?  -> yes: raise Offline (caller keeps last-known state, marked stale);
         |                  no breaker, quota or failure counter is touched              [O-43]
         v
   for p in chain (skip if: lacks capability | breaker OPEN | quota below reserve | !limiter.has_capacity())
         |
         +--> async with limiter[p]: result = await retry(op, p)       tenacity: 3 attempts max, transient only
         |         |
         |         +-- ok, data fresh ---------------------------> return (result, p.name)
         |         +-- ok, but StaleData (provider_ts too old,
         |         |   or unchanged N polls while 2nd moved) ---> mark stale, continue to next      [O-26]
         |         +-- RateLimited(retry_after) ----------------> breaker.trip(retry_after), continue
         |         +-- AuthError / BadData ---------------------> breaker.open(long), continue
         |         +-- TransientError after retries -------------> breaker.record_failure(), continue
         v
   AllProvidersFailed  ->  caller keeps last-known state, marks it stale (never blank)        [D-02]
                           if EVERY attempt this cycle (all chains) failed with connect/DNS
                           errors -> NetworkGate enters "offline" and rolls back those
                           failures from the breakers                                         [O-43]

   Sticky fallback: after failing over, stay on the fallback for 5 min before trying the higher
   provider again (only hysteresis kept from O-08; no weighted health score, per O-26).
```

| Piece | Behaviour |
|---|---|
| `CircuitBreaker` | CLOSED -> OPEN after 5 consecutive failures or one 429/401; OPEN cooldown 30 s doubling to 15 min (or `Retry-After`); HALF_OPEN allows one probe. Uses injected clock |
| `ProviderLimiter` | one `aiolimiter.AsyncLimiter` per provider at ~80% of the free limit (kept, O-46); created inside the running loop; Finnhub price and news share one limiter. Under `FakeClock` it is a pass-through (aiolimiter reads `loop.time()`, which a fake clock cannot drive) [O-38] |
| `QuotaCounter` | per provider per UTC day, persisted in `localdb` so restarts do not reset it; keeps a 10% reserve for backfill and on-demand calls |
| retry policy | `AsyncRetrying(wait=wait_random_exponential(0.5, max=10), stop=stop_after_attempt(3) | clock_stop_after(20), sleep=clock.sleep)`, only `TransientError` (timeouts, connect errors, 5xx); `clock_stop_after` reads `clock.mono()` [O-38] |
| `NetworkGate` | `observe_cycle(results)`: all providers in all chains failed with connect/DNS errors in one cycle -> `offline=True`, status event, those failures do not count toward breakers; while offline one cheap probe (Finnhub quote for one ticker) every `offline_probe_interval_s=10`; first success -> `offline=False`, polling resumes at once. Same gate is used at wake (step 3 of ARCH 3.2). Test: 30 min offline at 15:00 UK -> first good quote within 60 s of the network returning, all breakers CLOSED [O-43] |
| News fan-in | not either/or: the poller asks the top `fan_in=2` eligible media providers every cycle (D-07 needs outlet counts) [O-26] |

---

## 7. Providers

### 7.1 Protocols  [research 06 section 16]

```python
class Capability(StrEnum):
    QUOTE = "quote"; BARS = "bars"; EXTENDED = "extended_hours"
    NEWS = "news"; NEWS_SINCE = "news_since"; FILINGS = "filings"; OUTLETS = "outlet_count"

class Provider(Protocol):
    name: str
    capabilities: frozenset[Capability]
    async def aclose(self) -> None: ...

class PriceProvider(Provider, Protocol):
    async def get_quotes(self, tickers: Sequence[str]) -> list[PriceQuote]: ...
    async def get_bars(self, ticker: str, start: datetime, end: datetime, res: str = "5m") -> list[PriceBar]: ...

class NewsProvider(Provider, Protocol):
    async def get_news(self, tickers: Sequence[str], since: datetime, until: datetime | None = None) -> list[NewsItem]: ...

class OutletEnricher(Protocol):
    name: str
    async def outlets_for(self, query: str, since: datetime) -> list[NewsItem]: ...   # on demand only
```

Adapter rules: adapters only translate (HTTP call, map status codes to `reliability.errors`, parse into models with UTC timestamps, `source=self.name`). No retries, limits or breakers inside adapters. Adapters take an injected `httpx.AsyncClient`, so tests pass a client with a respx mock or a `ReplayTransport`.

### 7.2 Price adapters  [O-20, O-21, research 01]

| Adapter | Endpoint | Capabilities | Cadence | Notes |
|---|---|---|---|---|
| `finnhub` (primary) | `GET /api/v1/quote?symbol=` | QUOTE, (EXTENDED unverified) | 60 s, 04:00 to 20:00 ET | `c, pc, dp, t`; shares limiter with Finnhub news |
| `alpaca` (secondary) | `GET /v2/stocks/snapshots?symbols=...&feed=iex` | QUOTE, BARS | 30 s, 08:00 to 17:00 ET only | one call for all 5; `prevDailyBar.c` is prev close |
| `yfinance` (extended filler) | Yahoo quote via the `yfinance` library in `asyncio.to_thread` behind an injectable `fetch_fn` | QUOTE, BARS, EXTENDED | 5 min, backoff on 429 | optional extra; tests inject a fake `fetch_fn` (yfinance does not use httpx, so respx cannot mock it) |

Reference close (O-39, consultant objection 2): pinned once per `session_day`, independent of whichever provider serves the live price.

1. At the first poll of a session day (from 04:00 ET), accept a provider close only if its date can be checked and equals the date of `calendar.previous_regular_close(now)`: Alpaca `prevDailyBar.t`, or a dated 1d bar from any provider with `Capability.BARS` (Alpaca, yfinance).
2. Otherwise use our own last regular-session tick or 1d bar for that date (store or snapshot). Undated values (Finnhub `pc`, yfinance `regularMarketPreviousClose`) are never the reference; they are only a cross-check, because a provider can still serve the day-before close at 04:00 ET (research 08 row 11). The first provider that returns a valid dated close fixes the day's reference. If nothing dated exists yet (first ever run, before Alpaca hours), an undated close is used as a provisional reference: `/state` shows it with `confidence="low"`, and price-only ladder alerts are held (not dropped) until a dated close confirms it. This is the only case in which the reference is replaced during a session day.
3. Cross-check with a second source when one is fresh; a gap > 0.5% is logged and alerts that day carry `confidence="low"` [O-20, O-26].
4. The pinned value (`ref_price`, `ref_time`, `ref_source`) does not change for the rest of the session day, even after a failover. Only a `corporate_actions` override (split guard) adjusts it.

Required tests: (i) the day after a +5% close, the provider still returns the old `pc` at 04:00 ET -> no alert; (ii) failover Finnhub -> Alpaca mid-session with a 0.4% `pc` gap at a 3.8% move -> no alert, `ref_price` unchanged.

Extended-hours moves are labelled and carry `confidence="low"` until the Finnhub pre-market check is done live [O-21].

### 7.3 News adapters  [O-34, research 02]

| Adapter | Role | Endpoint | Cadence (active / quiet) |
|---|---|---|---|
| `edgar` | primary, always | getcurrent Atom `type=8-K` and `type=4`, plus `data.sec.gov/submissions/CIK##########.json` for 8-K `items`; header `User-Agent` from `SEC_USER_AGENT`; <=10 req/s | 1 min (06:00 to 22:00 ET) / 30 min |
| `ir_rss` | primary, always | per ticker feeds in config (NVDA, AMZN confirmed; AAPL, MSFT to verify; GOOGL none) | 3 min / 30 min |
| `finnhub_news` | media chain #1 | `company-news?symbol=&from=&to=` + `news?category=general|merger&minId=` | 2 min / 15 min |
| `massive_news` | media chain #2, deep backfill | `/v2/reference/news?ticker=` (data hourly), 5 req/min | 15 min / 60 min |
| `yahoo_rss` | media chain #3 | `feeds.finance.yahoo.com/rss/2.0/headline?s=` | 5 min / 30 min |
| `google_news` | enricher, on demand (the only one) | RSS search `when:1h`, back off 1 h on 429 | per enrichment candidate + 1 re-check (ARCH 10.4) |

Rejected: NewsAPI, Tiingo news, Benzinga, Marketaux and Alpha Vantage polling (O-34). Cut by O-46: GDELT (Google News RSS covers on-demand outlet counts) and the earnings-calendar adapter (EDGAR is already polled every minute 06:00 to 22:00 ET and Finnhub news every 2 min; O-01/O-16 key off event type, not the calendar). Quiet hours affect alerting only, never polling (research 02).

### 7.4 Recording and replay at the HTTP boundary  [D-14, O-06, O-32]

```
 live:    adapter --httpx--> network
                      |
                      +-- event hook --> Recorder --> data/recordings/YYYY-MM-DD/<provider>.jsonl
                                          strips token/apikey/api_key/key params and
                                          Authorization/X-Finnhub-Token/APCA-* headers;
                                          User-Agent replaced by "NewsEngine <redacted>"
                                          (it carries Danny's name and email) [O-45]

 replay:  adapter --httpx--> ReplayTransport(recordings, clock)
                               answers each request with the latest recorded response
                               whose ts <= clock.now() for the same (provider, path, params)
                               -> same parsers as live, never sees the future
```

Line format: `{"ts", "provider", "kind", "req": {"method", "url", "params"}, "status", "latency_ms", "body"}`. Failures (timeouts, 429, 5xx) are recorded too so failover replays. A unit test asserts no recorded line contains a secret value, a `token=` param or the configured `SEC_USER_AGENT` string [O-45]. Real recordings become committed fixtures only after scrubbing and a manual look (hardening step 3). `yfinance` records via a wrapper around `fetch_fn` in the same file format.

---

## 8. Price state  [D-06, D-08, D-16, O-24, O-26, O-35, O-39, research 03 section 5.2, research 08 rows 1, 10, 11, 12]

`PriceBook` keeps, per ticker, the latest quote, the pinned reference close for the session day (ARCH 7.2), `move_day_pct`, a short price history for `price_at()`, a confirm counter, the per-session high-water move, and freshness.

| Concept | Rule |
|---|---|
| Reference price (ladder, market-wide) | previous official regular-session close, pinned once per `session_day` and never changed by a failover (O-39). Stored on every alert as `ref_price`, `reference_type="prev_regular_close"`, `ref_time` [O-24] |
| `move_day` | `(price - ref_price) / ref_price * 100`, also in extended hours. Drives the 4/7/10% ladder, the 2.5% digest row and market-wide grouping |
| `move_since_news` | `(price - story.first_seen_price) / story.first_seen_price * 100`, where `first_seen_price = PriceBook.price_at(ticker, story.first_seen)` (last price at or before that time); evaluated over the 60 min after `first_seen` (max abs). **Drives the 1.5% early bar** (O-35): it catches the twitch after the news. Stored on the alert as `move_since_news_pct`, `news_ref_price`, `news_ref_time` |
| Confirmed | threshold crossed on `confirm_polls=2` consecutive polls; in PRE/POST the two polls must also be at least 3 min apart (thin liquidity, research 08 row 10) |
| Extended | `session in (PRE, POST)`: label "extended", `confidence="low"` [D-16, O-21] |
| Disagreement | when a second source is fresh and differs by > `disagreement_pp=0.5` on `move_day`: `confidence="low"`, logged [O-26] |
| Freshness | REGULAR: FRESH < 2 x poll interval, STALE < 10 min, else DEAD; PRE/POST: STALE < 30 min; CLOSED: last close is always FRESH |
| Stale-data failover | provider `observed_at` older than the STALE limit, or price unchanged for 5 polls while another provider moved -> `StaleData` -> chain moves on [O-26] |
| Price-only hold | a confirmed `price_only` ladder candidate is held for `price_only_hold_polls=1` more poll before the gates decide, so peers can be checked for a market-wide move [O-40] |
| Daily reset | ladders, confirm counters, budgets reset at 04:00 ET (`session_day`); the reference close is re-pinned at the same moment |

`rollup.py` builds OHLCV bars from ticks (1m), then 5m, 1h, 1d, as pure functions with deterministic `_id = "SYM|res|ISO"`. Used by the retention job and by backfill.

---

## 9. News understanding

### 9.1 Normalise  [O-17 layer 1, O-32, research 04 section 3]

- `canonical_url()`: lower-case host, drop `www.`/`m.`/`amp.`, force https, drop fragment and tracking params (config list), drop AMP forms, sort params, strip trailing slash. `url_key = sha1(canonical_url)`.
- `normalise_title()`: NFKC, lower, strip outlet suffixes, wire prefixes (`UPDATE 1-`, `CORRECTED-`, `EXCLUSIVE-`, `BRIEF-` ...), datelines, `(NASDAQ:NVDA)`, `$NVDA`; returns `(title_norm, flags{is_update, is_correction, is_exclusive})`.
- `title_key = sha1(outlet_id | title_norm | date)`.
- Timestamps: parse each provider format to UTC; reject > 5 min in the future; `published_at` older than 72 h on first sight falls back to `seen_at`.
- Storage policy: headline, snippet (<= 400 chars), URL, outlet, timestamps only. Article bodies are dropped at the adapter [O-32, research 08 row 27].

### 9.2 Relevance gate  [O-32 aliases, research 03 section 3.2]

| Check | Score |
|---|---|
| provider tags the ticker | +40 |
| headline contains ticker, company name or alias (word match, case-insensitive) | +50 |
| snippet only | +20 |
| roundup: tags `>= 3` watched tickers or matches roundup patterns ("stocks to watch", "Magnificent Seven", "market wrap", "biggest movers") | -30, and routed to the per-day roundup bucket (never seeds a story, never counts as an outlet) |
| primary source (EDGAR CIK match, own IR feed) | 100 |

Keep if `>= relevance_min (60)`. Price triggers run on GOOGL only; news matching uses the full alias list.

### 9.3 `count_outlets()`  [O-23, research 03 section 4, research 04 section 8]

```python
def count_outlets(articles: Sequence[Article], story_first_seen: datetime,
                  window: timedelta = VELOCITY_WINDOW) -> OutletCount:
    """The only outlet counter. Used by scoring (V) and clustering (story stats)."""
    # outlet identity = original publisher (syndicated_of resolved), aggregators excluded
    # tier-0 (filings, IR, PR wires) -> has_primary_source=True, adds 0 weight
    # W = sum of tier weights of DISTINCT outlets first seen within `window` of story_first_seen
    # also returns: distinct_outlets_total, tier1_outlets_in_window, outlets set
```

`V = 1 - exp(-W / k)` with `k=2.0`. The 30 min value is frozen for scoring; later pickup is shown but cannot re-trigger.

### 9.4 Rule classifier  [D-07, O-27, research 03 section 3.3]

Regex rules from research 03 table 3.3. Negative patterns first (force `OPINION` / `PRICE_EXPLAINER`). Confidence: headline 0.85, snippet only 0.6, hedge words x0.7, primary source 0.95. Rumour cues set `flags.rumour`. 8-K items and Form 4 map directly through `taxonomy`. No LLM classifier in the MVP (O-27); Claude may return a `type` in the summary call but the MVP stores it only for replay review.

### 9.5 Clustering  [O-17, O-22, O-31, D-11]

```
 new article a (relevant, not exact-dup)          per ticker in a.primary_tickers
        |
        v
 L2  syndicated copy:  word-3-gram Jaccard(a, member) >= 0.80, no hard conflict,
     look back 72 h (also closed stories)  ----------------------------------------> join, syndicated_of=member
        |
        v
 L3a singleton type rule: same ticker, same singleton EventType, story active,
     within 24 h, no hard conflict, same counterparty for MA_ACQUIRER  -------------> join
        |
        v
 L3b semantic (only if embedder.semantic):
     candidates = Store.similar(ticker, a.embedding, since=now-72h, k=10)   <-- D-11 vector search
     best story by max member cosine; centroid cos >= t_low - 0.10 (anti-chaining)
     cos >= t_high  -> join;   t_low <= cos < t_high and corroborated -> join
        |
        v
 new Story(seed=a), follows = older matching story outside lifespan (if any)

 hard conflicts (block any merge): type, fiscal period, money (5%), direction, counterparty, roundup
 windows: join only if now - last_seen <= 24 h and now - first_seen <= 72 h
```

| Embedder | `t_high` | `t_low` | Status |
|---|---|---|---|
| `minilm` (all-MiniLM-L6-v2, extra `ml`) | 0.80 | 0.62 | default when installed [O-19]; untuned starting point [O-31] |
| `hashing` (pure numpy) | n/a | n/a | lexical mode: L2 + L3a only; tests, build box, and runtime fallback with one warning if the model is missing (never crash, D-02) |
| `fixture` | per test | per test | tests with vectors generated on Danny's laptop (`@pytest.mark.needs_model` until then) |

Vectors are encoded in one batch per poll via `asyncio.to_thread`, cached by `sha1(text)`. Text = `title_norm + ". " + snippet[:300]`.

---

## 10. Scoring, alert tiers and gates

### 10.1 News score  [O-13, research 03 section 5.1]

```
N = 10 * S * confidence * novelty * (0.7 + 0.3 * V)          range 0..100
heavy    = N >= 55
critical = type.critical and heavy and confidence >= 0.9 and novelty == 1
           and (has_primary_source or tier1_outlets_in_window >= 2)
novelty  = 1.0 new story | 0.3 if it follows a same-type story from the last 7 days | 0.5 EARNINGS follow-ups after the first hour
```

### 10.2 Decision table (per ticker, on every story update and every price poll)

| Priority | Condition | Tier | Kind | Claude? |
|---|---|---|---|---|
| P1 | heavy story and abs(`move_since_news`) >= 1.5% confirmed (move measured from the price when the story was first seen, O-35) | INTERRUPT | `early_move` when abs(`move_day`) < 4%, else `news_and_move` | yes |
| P2 | abs(`move_day`) >= next ladder level (4, 7, 10) confirmed | INTERRUPT | `price_only` or `news_and_move` if a story is attached | only if a story is attached [O-15] |
| P2 | critical story and `critical_news_interrupts=true` | INTERRUPT | `critical_news` ("price not moved yet") | yes [O-14, O-33] |
| P3 | heavy with abs(`move_since_news`) < 1.5%, or N >= 30, or abs(`move_day`) >= 2.5%, or any `EARNINGS` story | DIGEST (stored as an Alert row) | | only if it becomes a digest headline item [O-28] |
| P4 | relevant, anything else | AMBIENT (Story only, visible in `/stories`, no Alert row, no push) | | no |

A 4% move with no story is a `price_only` candidate: after the one-poll hold and peer check (ARCH 10.3) it interrupts with the template reason "no clear news yet"; when a story attaches within 60 min the same alert is updated (`alert_updated`), not re-sent [O-15, O-40]. Earnings always get at least a digest entry, as a DIGEST Alert row [O-16, O-38]. Note: an 8-K EARNINGS alone scores 53.2 (just under heavy) and relies on that rule.

Corroboration [O-38, research 08 row 18]: every story-based alert carries `corroboration`. `single_source` (one distinct outlet, no primary source) is printed as "unconfirmed" by the composer; it does not block the alert, so a fake one-domain "X to be acquired" still reaches Danny but clearly marked.

### 10.3 Gates (state machine per ticker, per session day)  [O-13, O-24, O-32, O-38, O-40, O-41, O-47]

```
 candidate alert
     |
     v
 [split guard]  abs(move_day) >= 40%, or price/ref near a split ratio (1/2,1/3,1/4,1/5,1/10,1/20 or inverse),
     |          and no corroborating story -> HOLD (stored, not pushed) until a 2nd provider confirms price AND
     |          prev close, or a story arrives; corporate_actions overrides adjust ref_price          [O-32]
     v
 [price_only hold + peer check]  a price_only candidate waits one more confirm poll; then the other
     |          watched tickers are checked: if 2+ others are past market_wide_peer_frac (0.75) x trigger
     |          in the same direction, the candidate does NOT push on its own: it joins/creates ONE
     |          market_wide alert (members listed, later members update it). The group counts once
     |          against the budget (hourly and daily). Window market_wide_window_min=10        [O-24, O-40]
     v
 [one per story]  story already alerted at >= this tier -> update existing alert (alert_updated), stop.
     |            one upgrade allowed: DIGEST -> INTERRUPT when the price confirms
     |            carry-over rule: if the story was already delivered in a digest (digested_at set),
     |            it may become an INTERRUPT only when abs(move_day) reaches one ladder step above
     |            digested_ladder_level; otherwise update only                                  [O-41]
     v
 [interrupt window]  outside UK work hours (O-47) and type not in quiet_hours_breakthrough and below
     |          quiet_breakthrough_pct -> tier DIGEST_PRIORITY, deferred=true            [D-17, O-01, O-47]
     v
 [per-ticker cooldown]  last interrupt for this ticker < 60 min ago and priority not higher
     |                  -> DIGEST_PRIORITY.  Ladder escalations (7%, 10%) BYPASS this gate          [O-24]
     v
 [global budget]  >= 2 interrupts in the last hour or >= 6 today -> DIGEST_PRIORITY
     |            exempt from the HOURLY cap (still counted toward the daily cap of 6): ladder steps
     |            >= 7% and confirmed critical_news, so a 10% move is never silenced by the
     |            hourly budget                                                                  [O-40]
     v
 [dedupe]  Store.add_alert(alert) -> False if dedupe_key exists -> nothing published           [O-38]
     |
     v
 record: ladder level, last interrupt time/priority, counters (persisted in snapshot; rebuilt from
 today's stored Alert rows on start, ARCH 3.2 step 2)
```

Ladder: fire at 4%, then 7%, then 10%; a level re-arms only after abs(`move_day`) falls below 3%; reset at 04:00 ET.

Duplicate-alert seams with required tests (O-41, consultant objection 4):

| Seam | Scenario | Expected |
|---|---|---|
| restart | 4% alert at 15:00 UK, process restarts at 15:20, move still 4.5% | zero new interrupts (gate state rebuilt from stored alerts; `dedupe_key` backstop) |
| wake | 4% alert at 15:00 UK, laptop sleeps 1 h, wakes with move 4.6% | no re-fire; only a move that was not alerted before the sleep fires at wake |
| overnight carry-over | MSFT earnings deferred at 21:30 UK, digest at 09:00 UK; at 04:00 ET (09:00 UK) the ladder resets and pre-market is +6% vs the pre-earnings close | one digest entry, no interrupt for the same story in the same minute; an interrupt only if the move later reaches one more ladder step (7%) |

### 10.4 Enrichment trigger  [O-34, O-42, O-46, research 02 section 6]

Enrichment runs for a story when **either** (a) it first becomes heavy or a heavy-type story meets the 1.5% early bar on `move_since_news`, **or** (b) it is a candidate heavy story: severity `S >= 7` and `N >= 40` (O-42). Case (b) exists because a seed from an aggregator (Finnhub/Yahoo item with unresolved origin) has no outlet weight: a GOV_ACTION headline scores 9 x 0.85 x 0.7 = 53.6 and EXEC_EXIT 47.6, so without (b) such stories could never become heavy or critical.

`enrich.py` makes one Google News RSS call (company name + event keywords, `when:1h`; GDELT cut by O-46), merges outlet ids into the story (only items seen inside the 30 min window count for V) and schedules one re-check 15 min later. Never more than once + one re-check per story. Enrichment never blocks a decision: the decision is taken first and re-evaluated when enrichment lands. Required test: GOV_ACTION seen only via Yahoo, enrichment returns Reuters + Bloomberg within 30 min -> heavy and critical.

---

## 11. Summariser  [D-13, O-02, O-03, O-27, O-28, O-38, research 07]

```python
class Summariser(Protocol):
    async def summarise(self, req: SummaryRequest) -> SummaryResult: ...
```

```
 AlertComposer.compose(alert)
     |
     +--> text numbers (ticker, %, prices, session label) filled by code        [P4 principle]
     |    "unconfirmed" label added when corroboration == single_source           [O-38]
     |
     +--> needs Claude?  tier INTERRUPT/DIGEST_PRIORITY with >= 1 article, or digest headline item (top 5)
            |   no  -> reason = template ("no clear news yet") or top headline (status unsummarised)
            v   yes
          SummaryCache hit (story_id, story_version)? -> reuse
            v   miss
          BudgetGuard: calls today < 30, $ today < 0.50, $ month < 8, story calls today < 3 ? else fallback
            v
          Breaker closed? (3 failures -> open 5 min; spend cap -> open until 1st of month) else fallback
            v
          clock.wait_for(ClaudeSummariser.summarise(req), pipeline_deadline_s=8)   [O-38: clock-driven]
            |-- ok + guard.validate() passes -> reason, cited ids, status=summarised
            |-- late -> ship fallback now, patch alert when the result arrives (alert_updated)
            |-- error/refusal/invalid -> HeadlineFallbackSummariser
```

| Piece | Spec |
|---|---|
| Call shape | `model="claude-sonnet-5-5"`, `thinking={"type":"between_tools"}`, `output_config={"effort":"low","format":{"type":"json_schema","schema":SUMMARY_SCHEMA}}`, `max_tokens=400`, client `AsyncAnthropic(max_retries=2, timeout=30.0)`, `messages.create` + own Pydantic validation |
| Schema | `{reason, cited_ids[], catalyst_found, confidence: high|medium|low}`, `additionalProperties: false` |
| Guardrails | cited ids must exist; `catalyst_found` needs >= 1 id; <= 25 words (truncate to 30 max); every number in `reason` must appear in a cited title/snippet; direction mismatch lowers confidence; refusal -> fallback |
| Inputs | up to 8 articles, short ids `a1..a8`, snippets <= 400 chars, HTML stripped, article text only in the user message (untrusted) |
| Fakes | `FakeSummariser` (deterministic, modes: ok, overloaded, timeout, spend_cap, malformed, hallucinated_number, unknown_id, refusal); `CachedSummariser` for replay (hit = recorded text, miss = template, never calls the API) |
| Re-summarise | new articles joined and >= 10 min since last, or previous result unsummarised; max 3 per story per day (re-summarising on move buckets cut by O-46) |
| Cost | ~$0.005 per call, ~$3/month expected (research 07 section 8) |

---

## 12. Event bus and SSE stream  [O-05, O-25, O-29, research 09 sections 3, 5]

```python
class EventBus:
    async def publish(self, type_: str, payload: dict) -> BusEvent:
        # seq += 1; event_log.append(ev) (local SQLite, fast, never Mongo); ring buffer (1000);
        # put_nowait to each subscriber queue (256); a full queue drops that subscriber (it reconnects)
    def subscribe(self) -> Subscriber: ...
    def unsubscribe(self, sub: Subscriber) -> None: ...
    async def since(self, seq: int) -> list[BusEvent] | None: ...   # None = gap, client must resync
    last_seq: int
```

`EventLog` Protocol: `append`, `since`, `last_seq`. `SqliteEventLog` (in `state/local.sqlite3`, survives restarts, seq never goes backwards) for serve mode; `MemoryEventLog` for tests and replay.

Stream event types:

| `event` | When | Payload |
|---|---|---|
| `snapshot` | fresh connect without `Last-Event-ID` | all `TickerView` |
| `ticker` | price moved > 0.25% since last sent, max 1 per symbol per 30 s | `TickerView` |
| `alert` | INTERRUPT published | `Alert` |
| `alert_deferred` | quiet-hours or budget demotion to DIGEST_PRIORITY | `Alert` (`deferred=true`) |
| `alert_updated` | cause attached, summary patched, ladder member added to market-wide | `Alert` |
| `digest` | digest built (work start, wake, restart) | `Digest` |
| `status` | provider failover, staleness flips, Mongo outage start/end | `HealthStatus` |
| `resync` | `Last-Event-ID` older than ring buffer and log | `{reason, since}` -> client calls `GET /digest?since=` |

```
 client                          /stream                                EventBus
   | GET, Last-Event-ID: 41        |                                       |
   |------------------------------>| subscribe()  (BEFORE reading backlog) |
   |                               | since(41) ---------------------------->|
   |                               |<---------------- [42, 43, 44] --------|
   |<---- id:42, id:43, id:44 -----|                                       |
   |                               | live queue: skip seq <= 44            |
   |<---- id:45 ... ---------------|                                       |
   |   (if since() is None)        |                                       |
   |<---- event: resync -----------|  client fetches GET /digest?since=    |
```

`retry: 3000` on the first frame; FastAPI's 15 s ping comment keeps the connection alive. `?limit=N` closes after N events (test hook, works through `ASGITransport`).

---

## 13. API  [D-04, D-15, O-05, O-29, O-32]

FastAPI app built by `create_app(settings, clock, store, engine=None)`. Bound to `127.0.0.1:8787` on the laptop; in Docker `api.host=0.0.0.0` inside the container and compose publishes `127.0.0.1:8787:8787` only. Reads never call a provider (D-04); every response is served from the Store, PriceBook or snapshot.

| Method and path | Returns | Notes |
|---|---|---|
| `GET /healthz` | 200 / 503 | liveness: heartbeat ran within 3 x tick and supervisor alive. Provider trouble does NOT make it 503 |
| `GET /health` | `HealthStatus` | version, uptime, last wake gap, per provider (breaker, active, last ok, quota used/left, sticky), per ticker freshness, store mode (`mongo`, `mongo_degraded`, `memory`), outbox depth, Claude calls/spend today, `next_session_change` [O-99] |
| `GET /state` | `list[TickerView]` | always 200 with data and `as_of`, `stale`, `age_s`, `provider`, `session`, `move_day_pct`, `ref_price`, `ref_time`, `ref_source` (a stale reference is visible). A price of an earlier day keeps that day's move and close [O-99] |
| `GET /tickers/{sym}` | `TickerDetail` | plus latest why-line, top 3 stories, last alert |
| `GET /stories?ticker=&since=&limit=` | `Page[StoryView]` | `Store.stories()`; scored stories including ones that did not alert (threshold debugging) |
| `GET /alerts?since=&symbol=&tier=&after_seq=&limit=` | `Page[AlertView]` | an `Alert` plus `reason_text` and `outlet_count` [O-99]. `Store.alerts(tiers=...)`; `tier` may repeat; cursor = `seq`, same key as the stream |
| `GET /digest?since=` | `Digest` | built on demand from stored DIGEST_PRIORITY and DIGEST Alert rows (never calls Claude; uses stored summaries) |
| `GET /digests/latest` | `Digest` | last delivered digest |
| `GET /stream` | SSE | `Last-Event-ID` header, `types=` filter, `limit=` test hook |

No auth on localhost for the MVP; a bearer token from env is a pre-cloud task (D-09).

### 13.1 Terminal feed  [D-15, research 09 section 6]

`python -m newsengine.feed` (or `newsengine feed`) is just another SSE client: `httpx` + `httpx-sse`, reconnect loop that resends `Last-Event-ID`, `rich` rendering. On `resync` it fetches `/digest?since=`. Single-source alerts show "unconfirmed".

```
 14:31:05  NVDA  -5.2%  REG   US widens chip export curbs to cover H20 (Reuters, Bloomberg)      [alert]
 14:31:05  AAPL  +0.4%  REG                                                                       [ticker]
 21:07:12  MSFT  +6.1%  POST  low-conf  Q2 revenue beat; Azure growth 38% (company 8-K)           [deferred]
 09:00:00  DIGEST while you were away: 3 items (MSFT earnings, NVDA analyst, AMZN outage)          [digest]
```

---

## 14. Storage

### 14.1 Store Protocol  [D-11, O-12, O-22, O-25, research 05 section 6]

```python
class Store(Protocol):
    # lifecycle
    async def init(self) -> None: ...                   # Mongo: collections, indexes, validators (idempotent)
    async def close(self) -> None: ...
    async def ping(self) -> bool: ...
    # prices
    async def add_ticks(self, ticks: Sequence[PriceTick]) -> None: ...
    async def ticks(self, symbol: str, start: datetime, end: datetime) -> list[PriceTick]: ...
    async def upsert_bars(self, bars: Sequence[PriceBar]) -> None: ...
    async def bars(self, symbol: str, res: str, start: datetime, end: datetime) -> list[PriceBar]: ...
    async def set_latest(self, p: LatestPrice) -> None: ...
    async def latest(self, symbol: str) -> LatestPrice | None: ...
    async def all_latest(self) -> list[LatestPrice]: ...
    # news
    async def find_exact(self, provider_id: str | None, url_key: str, title_key: str) -> Article | None: ...
    async def upsert_article(self, a: Article) -> bool: ...                 # True if new
    async def recent_articles(self, ticker: str, since: datetime) -> list[Article]: ...
    async def similar(self, ticker: str, vector: Sequence[float], since: datetime,
                      k: int = 10) -> list[tuple[Article, float]]: ...       # O-22
    async def upsert_story(self, s: Story) -> None: ...
    async def get_story(self, story_id: str) -> Story | None: ...
    async def active_stories(self, ticker: str, since: datetime) -> list[Story]: ...
    async def stories(self, since: datetime, ticker: str | None = None,
                      limit: int = 100) -> list[Story]: ...                  # O-38, for GET /stories
    # alerts and digests (DIGEST and DIGEST_PRIORITY items are Alert rows too, O-38)
    async def add_alert(self, a: Alert) -> bool: ...                        # False if dedupe_key exists
    async def update_alert(self, a: Alert) -> None: ...
    async def alerts(self, since: datetime | None = None, symbol: str | None = None,
                     tiers: Sequence[Tier] | None = None,                   # O-38, digest builder + /alerts?tier=
                     after_seq: int | None = None, limit: int = 100) -> list[Alert]: ...
    async def add_digest(self, d: Digest) -> None: ...
    async def latest_digest(self) -> Digest | None: ...
    # ingest state
    async def get_ingest_state(self, key: str) -> IngestState | None: ...
    async def set_ingest_state(self, s: IngestState) -> None: ...
    # retention
    async def compact(self, kind: str, from_tier: int, to_tier: int,
                      older_than: datetime, unset_fields: Sequence[str]) -> int: ...
    async def expire(self, now: datetime) -> int: ...                       # memory emulates TTL; Mongo no-op
```

Rules: stores never read the clock (every time-dependent call takes `now`/`since`); they take and return models; BSON mapping only lives in `MongoStore`; the tier field table lives in `engine/retention.py` and is passed into `compact()` as plain field lists, so `store/` never imports it (layering, O-38). The contract suite covers `alerts(tiers=...)`, `stories()` and `add_alert` dedupe from P1.

### 14.2 Three implementations, one contract

```
                              Store Protocol
              +-------------------+-------------------+
              |                   |                   |
       InMemoryStore         MongoStore          DurableStore  (production with Mongo)
       dicts + lists         PyMongo async       wraps MongoStore:
       numpy similar()       $vectorSearch          writes -> InMemory hot window + SQLite outbox
       (tests, offline,      exact:true filtered    drainer task -> MongoStore (retry, backoff)
        build box)           by ticker + time       reads  -> hot window first, Mongo for history
                                                    Mongo down: reads from hot window + snapshot,
                                                    writes queue in outbox, nothing blocks

 contract suite tests/contract/test_store_contract.py runs against:
   memory  (always)  |  durable(memory-backed fake Mongo)  (always)  |  mongo  (only when MONGODB_URI is set)
 includes: same similar() candidates from both stores for the same data   [O-22]
```

`similar()`: `InMemoryStore` uses numpy cosine over embeddings of articles for that ticker since `since`. `MongoStore` runs `$vectorSearch` with `exact: true`, `filter: {tickers: ticker, published_at: {$gte: since}}` on index `articles_embedding` (1 of the 3 M0 slots); if the index is missing it falls back to loading those embeddings and doing the numpy path. Thresholds and merge guards stay in Python, shared [O-22].

### 14.3 Local durability: snapshot and SQLite  [O-25, research 06 section 7]

| Artifact | Content | Written | Read |
|---|---|---|---|
| `state/last_known.json` | `LatestPrice` per ticker (with the pinned reference), provider status, ladder and budget state, watermarks, last digest time | atomically (temp + `os.replace`) every 30 s and on shutdown | at start, before the first poll; gate state is then reconciled with today's stored Alert rows (O-38) |
| `state/local.sqlite3` (`journal_mode=WAL`, `synchronous=NORMAL`) | table `bus_events` (EventLog), `outbox` (pending Mongo writes: op, collection, doc, attempts), `quota` (daily counters), `kv` | via `asyncio.to_thread`, short transactions | EventLog, drainer, QuotaCounter |
| `state/rows.sqlite3` (WAL) | `docs(kind, id, doc)`: every row of the store as JSON, only when `MONGODB_URI` is empty (O-88) | by a background task, in a worker thread, one transaction per batch | `LocalStore.init`, once at start |

Mongo outage sequence (tested with a simulated 1 h outage):

```
 t=0     Mongo ping fails -> store mode "mongo_degraded", status event on bus, /health shows it
 0..60m  alerts still computed and published (bus -> SQLite log), API serves hot window + snapshot,
         writes accumulate in outbox (bounded by disk, not memory)
 t=60m   ping ok -> drainer replays outbox in order (idempotent upserts by _id), status event
 result  no lost alerts, no blocked publishes, no blank API
```

### 14.4 Mongo collections  [D-11, O-11, O-12, research 05 sections 2, 3]

| Collection | Type | Key indexes | Lifetime |
|---|---|---|---|
| `price_ticks` | time series (`timeField: ts`, `metaField: meta{symbol, source}`, granularity seconds) | `{meta.symbol:1, ts:-1}` | `expireAfterSeconds` 14 d |
| `price_bars` | normal, `_id="SYM|res|ISO"` | `{symbol, res, t}` unique, `{expire_at}` TTL 0 | 1m 14 d, 5m 31 d, 1h 92 d, 1d forever |
| `latest_prices` | normal, `_id=symbol` | | upsert forever |
| `articles` | normal, `_id=url_key`, `$jsonSchema` requires `url, headline, one_line, published_at` (action error, level moderate) | `{tickers, published_at}`, `{story_ids}`, `{tier, published_at}`, vector index `articles_embedding` (384 dims cosine, filters `tickers`, `published_at`) | forever, compacted |
| `stories` | normal, validator on `headline, one_line, sources.url` | `{ticker, last_seen}`, `{tier, first_seen}` | forever, compacted |
| `alerts` | normal, validator on `message/reason, url` | `{created_at}`, `{symbol, created_at}`, `{dedupe_key}` unique, `{seq}` | forever, compacted |
| `digests` | normal | `{created_at}`, `{expire_at}` TTL 0 | 12 months |
| `ingest_state` | normal, `_id=key` | | upsert forever |
| `retention_runs` | normal | `{started_at}` TTL 90 d | 90 d |

Embeddings are stored as BSON binary float32 vectors. `AsyncMongoClient` is created in the FastAPI lifespan in the same loop as the engine (not thread safe).

---

## 15. Retention job  [D-12, O-12, O-38, O-46, research 05 section 4]

`engine/retention.py` (moved from `store/`, O-38). `RetentionJob.run(now)` every 15 min and once at startup. Every step is idempotent; the job never deletes articles, stories or alerts (TTL deletes ticks, bars, digests, run logs).

```
 age:   0 ------- 14 d ------- 1 m ------- 3 m ------- 6 m ------- 12 m ------------> forever
 tier:  |   T0     |    T1      |    T2     |    T3     |    T4     |       T5
 price: ticks+1m   | 5m bars    | 1h bars   | 1d bars   | 1d bars   | 1d bars
 art.:  full       | -raw,-snippet,-embedding | stub     | stub      | stub      | stub
 story: full       | -price_path| -article_ids          | non-alerted: -summary | all: -summary
 alert: full       | -gate_trace| same      | -delivered| stub      | stub
 FOREVER at every tier: url (or sources[].url) + headline + one_line   (validator + invariant test)
```

No special cases beyond the generic `TIER_FIELDS` compaction plus the forever-fields invariant (the "story sources capped at 10" case is cut by O-46). Steps: (1) roll up ticks to 1m for the last 2 h; (2) roll up 5m/1h/1d over trailing windows; (3) `compact()` per kind per tier boundary using the shared `TIER_FIELDS` table; (4) `expire(now)` (memory store emulates TTL); (5) record a `retention_runs` doc. On Mongo each compaction step is one `update_many` with `$unset` + `$set: {tier}`.

---

## 16. Engine runtime  [O-07, O-09, research 06 sections 1, 2, 8]

```
 asyncio.run(main())
   |
   +-- uvicorn.Server(config).serve()           FastAPI app; lifespan starts/stops Engine
   |
   +-- Engine (lifespan)
         Supervisor  (each child wrapped in supervised(): catch Exception, log, backoff 1,2,4..60 s,
         |            restart; only CancelledError propagates; TaskGroup used only for shutdown)
         +-- heartbeat / wake detector        every 5 s
         +-- network gate probe                every 10 s, only while offline [O-43]
         +-- PricePoller                       sleep_until(next_due), chunked <= 5 s
         +-- NewsPoller (primaries + media fan-in)
         +-- enrichment worker                 bounded queue of on-demand outlet lookups
         +-- backfill worker                   on start and on WakeEvent
         +-- summary sweeper                   re-summarise unsummarised alerts from last 2 h when breaker closes
         +-- digest scheduler                  work-start crossing, wake, restart
         +-- snapshot writer                   every 30 s
         +-- retention job (engine/retention)  every 15 min
         +-- outbox drainer (DurableStore)     continuous with backoff
```

On start the Engine rebuilds gate state from today's stored Alert rows before the first evaluation (O-38). `Engine` is the only place that wires components; it exposes `on_price_quotes()`, `on_news_items()`, `evaluate(ticker)`, `build_digest(reason)`. The same `Engine` runs under `FakeClock` + `ReplayTransport` for replay, so live and replay share one code path. CPU-bound work (embedding encode, calendar precompute) runs in `asyncio.to_thread`.

---

## 17. Replay harness  [D-14, O-06, O-44, O-46, research 03 section 6, research 09 section 7]

Built in P9a, before Mongo (O-44), so a time cut hits storage polish, not the tuning tool.

```
 newsengine replay --day 2026-12-17 [--config cfg.toml] [--labels labels.yaml] [--out runs/<id>/]
 newsengine replay --days 2026-12-10..2026-12-17 --compare base.toml trial.toml --labels labels.yaml
        (D-14: "change 4% to 3%, replay, compare": runs the range once per config, prints one
         side-by-side metrics table; the grid sweep is cut by O-46)

   FakeClock(start=day 04:00 ET)                          fresh InMemoryStore, MemoryEventLog
        |                                                  CachedSummariser (never the API)
        v                                                  embedder from config (hashing in CI)
   Engine(providers with ReplayTransport over data/recordings/<day>/)
        |  clock.run_until(day 20:00 ET)
        v
   runs/<id>/alerts.jsonl  stories.jsonl  report.md  report.json  config.toml  config_hash
```

| Metric | Definition | Starting target |
|---|---|---|
| must-alert recall | `must_alert` labels hit by an INTERRUPT (or DIGEST_PRIORITY in quiet hours), match window [start - 15 min, end + 60 min] | 100% |
| interrupts per normal day | median over days without a must event | 0 to 2 |
| precision | matched alerts / alerts (duplicates excluded) | >= 70% to start |
| lead time | median first alert ts - label start | < 5 min |
| duplicate rate | pushes per story | 1.0 |
| Claude calls per day | from CachedSummariser hits + misses | <= 30 (expect ~20) |

Determinism: sorted inputs by `(ts, symbol, id)`, seeded jitter, FakeClock tie counter, clock-driven timeouts and retries (O-38), limiters pass-through under FakeClock, no wall clock. Golden test: a committed fixture day replayed twice gives byte-identical `alerts.jsonl` equal to `tests/fixtures/golden/alerts.jsonl`.

---

## 18. Docker and local service  [D-09, O-29, research 06 sections 13, 14]

```
 Dockerfile:  python:3.12-slim (multi-arch), non-root user, WORKDIR /app, pip install .[yahoo]
              (optional build arg ML=1 installs .[ml] and downloads MiniLM at build time),
              VOLUME /app/state /app/data, ENV NE_API__HOST=0.0.0.0,
              HEALTHCHECK python -c urllib GET http://127.0.0.1:8787/healthz
 compose:     restart: unless-stopped, env_file: .env, ./config.toml:/app/config.toml:ro,
              ports: "127.0.0.1:8787:8787", volumes ./state ./data
 laptop:      make run  (venv)   (launchd script cut by O-46)
```

---

## 19. Component to decision map

| Component | Module(s) | Implements |
|---|---|---|
| Watched tickers, aliases | `config.py`, `taxonomy.py`, `news/relevance.py` | D-01, O-32 (GOOG/GOOGL/Alphabet/Google) |
| Never blank, stale flags | `prices/book.py`, `store/snapshot.py`, `api/views.py` | D-02, D-04, D-05, O-32 (`stale`/`as_of`) |
| Free providers only | `providers/*` | D-03, O-20, O-34 |
| Background pull, reads are free | `engine/`, `api/` | D-04, O-07 |
| Failover per data type | `reliability/chain.py`, `prices/service.py`, `news/poller.py` | D-05, O-08 as revised by O-26; prices Finnhub -> Alpaca -> yfinance, news Finnhub + EDGAR + RSS (O-46) |
| Price trigger 4%, ladder, re-arm | `scoring/decide.py`, `scoring/gates.py` | D-06, O-13, O-24 |
| Pinned reference close | `prices/book.py` | O-24, O-39 |
| News by type + outlet pickup | `taxonomy.py`, `classify/rules.py`, `news/outlets.py`, `scoring/score.py` | D-07, O-13, O-23 |
| Early bar 1.5% with heavy news | `prices/book.py` (`price_at`), `scoring/decide.py` | D-08, O-35, O-48 (`move_since_news` from the price when the story was first seen; the 4% ladder uses the previous close per O-24) |
| Docker, config file, no hardcoded keys | `config.py`, `Dockerfile`, compose | D-09, O-29 |
| Backfill + digest on wake/restart | `engine/wake.py`, `engine/backfill.py`, `digest/builder.py` | D-10, O-09, O-32 (digest timing) |
| MongoDB time series, documents, vector search | `store/mongo.py`, `store/base.py` | D-11, O-11, O-12, O-22 |
| Retention tiers, links forever | `engine/retention.py`, `prices/rollup.py` | D-12, O-12, O-38 (moved to engine), O-46 (no source-cap case) |
| Claude Sonnet summaries only past the trigger | `summarise/*`, `alerts/composer.py` | D-13, O-02, O-03, O-28; O-04 removed by O-27 |
| Record everything, replay, compare two configs | `recording/*`, `replay/*` | D-14, O-06, O-32 (keys stripped), O-45 (User-Agent scrubbed), O-46 (compare, no sweep) |
| FastAPI + SSE + terminal feed | `api/*`, `bus/*`, `feed/*` | D-15, O-05, O-29 |
| Extended hours labelled | `market/sessions.py`, `prices/book.py` | D-16, O-20, O-21 |
| Interrupt window = UK work hours, rest to digest | `market/quiet.py`, `scoring/gates.py`, `digest/builder.py` | D-17, O-01, O-32, O-47 |
| Python + FastAPI | whole repo | D-18 |
| Offline build, fakes, stand-in DB | `store/memory.py`, fakes, `recording/replay.py`, `cluster/embedder.py` | D-23, O-12, O-19, O-31 |
| Injected clock, chunked sleeps, clock-driven timeouts | `clock.py`, `scheduling.py`, `reliability/retry.py`, `reliability/limiter.py` | O-06, O-07, O-30, O-38 (`Clock.wait_for`) |
| Market calendar, DST | `market/calendar.py`, `market/sessions.py` | O-10 |
| Clustering 3 layers | `cluster/*` | O-17, O-22, O-23, O-31 |
| No-move critical news | `scoring/decide.py` (`critical_news_interrupts`) | O-14 kept as O-33 |
| Move with no news | `scoring/decide.py`, `alerts/composer.py` | O-15 |
| Earnings always in digest | `scoring/decide.py`, `digest/builder.py` | O-16, O-01 |
| Market-wide grouping, price-only hold, hourly-cap exemptions | `scoring/gates.py` | O-24, O-40 |
| No duplicate alerts (dedupe_key, rebuild on start, digest carry-over) | `models.py`, `store/*`, `scoring/gates.py`, `engine/pipeline.py` | O-38, O-41 |
| Single-source label | `news/outlets.py`, `alerts/composer.py` | O-38 |
| Enrichment for candidate-heavy news | `scoring/enrich.py`, `providers/news/google_news.py` | O-34, O-42, O-46 |
| Network gate (Wi-Fi loss is not 5 provider failures) | `reliability/netgate.py`, `reliability/chain.py`, `engine/wake.py` | O-09, O-43 |
| Mongo outage plan | `store/durable.py`, `localdb.py`, `bus/log.py`, `store/snapshot.py` | O-25 |
| Split guard | `scoring/split_guard.py`, `[corporate_actions]` | O-32 |
| Reject future timestamps, no full text | `news/normalise.py`, `models.py` | O-32 |
| Secrets hygiene | `config.py`, `recording/recorder.py`, `.pre-commit-config.yaml`, `logging.py` | D-09, O-32, O-45 |
| Build order | BUILD_PLAN.md | O-36 (plan sections are the phase plans), O-44 (P6a/P6b, P8a/P8b, P9a/P9b) |

---

## 20. Open items flagged for Danny (not blocking the build)

| Item | Default in code | Decision |
|---|---|---|
| Quiet hours vs earnings (nothing breaks through) | `quiet_hours_breakthrough=[]` | O-01 |
| Confirmed critical news interrupts before a move | `critical_news_interrupts=true` | O-33 |
| Vector search on the hot path (restored) | `MongoStore.similar()` uses `$vectorSearch` | O-22 |
| Default embedder MiniLM (PyTorch, heavy); potion cut | `minilm`, hashing fallback | O-19, O-31, O-46 |
| Interrupt window = UK work hours whatever the US session (so US evening trading and after-hours earnings are digest-only) vs "stay quiet while you work" | Mon-Fri 09:00-18:00 London | D-17, O-47 |
| Market-wide grouping: 3 tickers / 10 min, peers past 0.75 x trigger | config | O-24, O-40 |
