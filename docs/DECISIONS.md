# Decision log

Every decision, who made it, and why. `D-xx` = decided by Danny in the planning chat (17 Dec 2026). `O-xx` = decided by the orchestrator overnight, each cross-checked by the consultant.

## Decisions from Danny

| ID | Area | Decision |
|---|---|---|
| D-01 | Scope | MVP watches 5 US stocks: NVDA, AAPL, MSFT, GOOGL, AMZN (configurable). Company news and price moves only |
| D-02 | Priority | Availability over latency. Must be usable any time; never a blank screen. Slightly stale beats broken |
| D-03 | Cost | Free tiers only for data. No subscriptions for the MVP |
| D-04 | Usage pattern | Engine pulls on its own schedule in the background; the user only reads saved state (10 to 50 reads a day costs no API calls) |
| D-05 | Availability | At least two data sources per data type with automatic failover; last known state always cached |
| D-06 | Price trigger | Plain percentage move, default 4%, configurable. Not a per-stock volatility measure (for now) |
| D-07 | Cause trigger | Judge news by type (earnings, CEO exit, lawsuit, takeover, government ban...) plus how many outlets pick it up quickly. Strongest alert = heavy news + an early price move together. Do not try to predict price |
| D-08 | Early bar | A smaller early move (around 1.5%) only counts when heavy news lands too |
| D-09 | Hosting | Runs on the laptop for the MVP; must be easy to move to cloud later: Docker + config file, no hardcoded keys |
| D-10 | Offline digest | On wake / restart, backfill what was missed and produce a "while you were away" digest (top items) |
| D-11 | Storage | MongoDB (Danny has Atlas). Time series for prices, documents for news, vector search for dedupe |
| D-12 | Retention | Full detail for 2 weeks, then progressively less detail at 1, 3, 6, 12 months. Source links kept forever at every age |
| D-13 | Summariser | Claude Sonnet via API (Danny's ~$100 credits), only for events that pass the trigger, ~20 calls/day |
| D-14 | Testing | Record everything; replay recorded days to tune triggers |
| D-15 | Output (no UI yet) | Local FastAPI API with a live event stream (for the future notch UI) + a terminal feed |
| D-16 | Extended hours | Track pre-market and after-hours, label moves as extended |
| D-17 | Quiet hours | Default to UK work hours, configurable; outside them, items roll into the digest instead of interrupting |
| D-18 | Stack | Python + FastAPI (Danny's usual backend) |
| D-19 | Process | Research first (many agents), research continues throughout. Each phase: planner, builder, reviewer are separate agents. No phase moves on until review passes and tests pass. Consultant cross-checks the orchestrator |
| D-20 | GitHub | Coordinate through issues and PRs; frequent checkpoint commits; PRs self-merged into main only after reviewer approval, tests run at every review |
| D-21 | Understanding | Every PR includes a plain "what was built, why, how" so Danny can catch up in the morning |
| D-22 | After MVP | Harden and test only until Saturday. No new features |
| D-23 | Offline build | Live price streams and MongoDB are unreachable from the cloud build box: build against recorded/fake data and a stand-in DB; Danny connects real sources himself |

## Orchestrator decisions

(Added below as they are made.)
| ID | Area | Decision | Why |
|---|---|---|---|
| O-01 | Quiet hours vs earnings | Default: nothing breaks through quiet hours; earnings/halts go to the top of the digest. A configurable `quiet_hours_breakthrough` list (empty by default) lets Danny opt event types in | D-17 says outside work hours items roll into the digest; Big Tech earnings land ~21:00 UK. Flagged for Danny to confirm (research #8) |
| O-02 | Summariser model | `claude-sonnet-5-5` with thinking off (`thinking={"type":"between_tools"}`), structured output via `output_config.format`; numbers in alerts come from code, Claude only explains | Verified in research #7; matches D-13 |
| O-03 | Claude spend guard | In-app cap $0.50/day and $8/month; template fallback (top headline, marked unsummarised) when capped or API down | ~$3/month expected; protects Danny's $100 credits |
| O-04 | Borderline classification | Optional Haiku 5.5 classifier for unclear news, behind a flag OFF by default | Extends beyond D-13, so off unless Danny enables it |
| O-05 | Live stream | SSE (FastAPI built-in, sse-starlette fallback), monotonic `seq` ids, Last-Event-ID replay, bind 127.0.0.1 only | One-way push, auto-reconnect; research #9 |
| O-06 | Time and replay | Injected clock everywhere (no wall-clock calls in core), raw provider responses recorded to JSONL per day, replays use same parsers and never call Claude | Deterministic tests and threshold tuning (D-14) |
| O-07 | Process model | One process, one asyncio loop (FastAPI + supervised pollers; a crashed poller restarts alone). Plain asyncio loops, sleep <=5 s, due times on wall clock | Survives macOS sleep; research #6 |
| O-08 | Resilience libs | aiolimiter per provider at ~80% of free limit, tenacity retries (timeouts/5xx), own circuit breaker, scored failover chain with hysteresis, persisted daily quota counters | Availability first (D-02, D-05) |
| O-09 | Sleep/wake | Heartbeat detects gaps; on wake backfill from last-fetched marks, build digest, no live alerts for backfilled items | D-10 |
| O-10 | Calendar | pandas_market_calendars behind own wrapper; store UTC, sessions in New York time, quiet hours in London time; DST tests | Research #6 and #8 |
| O-11 | Mongo driver | PyMongo `AsyncMongoClient` (pymongo>=4.13,<5); Motor is end-of-life | Research #5 |
| O-12 | Storage shape | `Store` protocol with `InMemoryStore` (default in tests/offline) and `MongoStore`; raw ticks in a 14-day time series; bars and news in normal collections; retention job in Python steps T0..T5; url+headline+one-line summary never removed (schema validator enforces) | D-11, D-12, D-23 |
| O-13 | Scoring | 16 event types with severity 0-10; news score `N = 10*S*conf*novelty*(0.7+0.3V)`; heavy news N>=55; tiers interrupt/digest/ambient per research #3; cooldowns: one alert per story, price ladder 4/7/10% re-arm below 3%, 60 min per stock, max 2/hour and 6/day | Research #3, D-06..D-08 |
| O-14 | No-move critical news | A confirmed critical event (filing or two major newsrooms) interrupts even before the price moves | Danny wants the cause before the outcome (D-07) |
| O-15 | Move with no news | A 4% move with no news interrupts immediately; the cause is attached when found | D-06 plain % trigger |
| O-16 | Earnings with small move | Earnings always get a digest entry, interrupt only via normal rules | Avoid alert fatigue |
| O-17 | Clustering | Three layers: exact dedupe (canonical URL/id/title) -> wire-copy overlap >=0.80 -> embeddings; per-ticker online clustering, 24h idle / 72h max window; event-type rule; merge blockers; outlets counted by original publisher | Research #4 |
| O-18 | Vector search | Matching runs in-process (numpy) for both stores; Atlas only stores vectors. Narrows D-11 (vector search not used for matching) so offline/in-memory and Mongo share one code path. Flagged for Danny | Research #4, D-23 |
| O-19 | Embedder | Pluggable; default all-MiniLM-L6-v2 (thresholds tuned for it), deterministic hashing stand-in for tests/offline | Build box cannot download models |
| O-20 | Price sources | Chain: Finnhub /quote (primary, 60 s) -> Alpaca IEX snapshots (secondary, 08:00-17:00 ET) -> yfinance (extended hours, 5 min, backoff) -> Twelve Data (emergency). Poll 04:00-20:00 ET weekdays; cached state otherwise. Previous close cross-checked daily across two sources | Research #1, D-03, D-05, D-16 |
| O-21 | Extended-hours data gap | Free extended-hours coverage is weak; extended moves are labelled and treated as lower confidence. Needs a live Finnhub check in US pre-market by Danny | Research #1 |

## Revisions after consultant review 1 (issue #10)

Where a revision conflicts with an earlier row, the revision wins.

| ID | Revises | Decision |
|---|---|---|
| O-22 | O-18 | Restores D-11: `Store.similar()`; `MongoStore` uses Atlas `$vectorSearch` filtered by ticker and time, `InMemoryStore` uses numpy; thresholds and merge guards shared in Python; contract test asserts both stores return the same candidates |
| O-23 | O-13, O-17 | One `taxonomy.py` enum for event types and one `count_outlets()`: 30-minute pickup window, PR wires raise confidence but add no outlet weight, roundup = mentions 3 or more watched tickers |
| O-24 | O-13 | Price ladder steps (7%, 10%) bypass the per-ticker cooldown; a market-wide move (3+ watched tickers same direction within 10 min) sends one grouped alert instead of hitting the hourly cap; % move always measured against the previous official regular-session close, stored on each alert with `reference_type` |
| O-25 | O-12 | Mongo outage plan: local snapshot of last known state plus a local write-ahead log (SQLite) that drains to Mongo on recovery; the event bus never awaits Mongo; test simulates a 1-hour outage |
| O-26 | O-08 | Simplified: ordered provider chain + circuit breaker + quota counters; failover also triggers on stale data (provider timestamp too old); news pulls from the top 2 providers (D-07 needs outlet counts); price disagreement between sources marks the alert low-confidence. No weighted health scoring |
| O-27 | O-04 | Haiku classifier dropped from the MVP; v2 idea |
| O-28 | O-03 | Also cap Claude calls at 30/day (D-13 expects ~20); only interrupt and digest-headline events call Claude |
| O-29 | O-05 | In Docker the server binds 0.0.0.0 inside the container and is published to 127.0.0.1 on the host only |
| O-30 | O-06/O-07 | Clock sleeps are always chunked to 5 s or less, including in the injected clock |
| O-31 | O-19 | Wording fix: clustering thresholds are untuned starting points, to be calibrated by replay |
| O-32 | gaps | MVP must also include: split/reverse-split sanity guard (ignore >=40% move without corroborating news until confirmed), GOOG/GOOGL/Alphabet/Google alias map, `stale`/`as_of` in API, API keys stripped from recordings, quiet-hours digest delivered at the start of work hours and on wake, reject timestamps more than 5 min in the future, store headline + snippet + URL only (no full article text) |
| O-33 | O-14 kept, flagged | Keeps "confirmed critical news interrupts before a move" (Danny said in the planning chat he would prioritise the cause), behind config `critical_news_interrupts` default on. Flagged for Danny |
| O-34 | News sources | Primary: Finnhub company-news (+ market/merger feed) and SEC EDGAR 8-K/Form 4 (declared User-Agent, <=10 req/s; 8-K items map to event types) plus company newsroom RSS. Secondary: Massive news (hourly), Yahoo per-ticker RSS. On-demand only: GDELT, Google News RSS for outlet counts. Rejected: NewsAPI, Tiingo news, Benzinga. Outlets = publisher domain, excluding aggregators and wires | Research #2 |
| O-35 | Early 1.5% bar | Measured from the price when the story was first seen (`move_since_news`), so it catches the twitch after the news; the 4% ladder and market-wide alerts use the previous official close (O-24). Both values stored on the alert | D-07/D-08 intent: heavy news plus the price starting to move |
| O-36 | Per-phase plans | The planner's BUILD_PLAN.md phase sections are detailed enough to be the per-phase plans; a separate docs/plans/phase-N.md is written only if a phase is split or changed. Planner, builder and reviewer remain separate agents | Saves a step without merging roles |
| O-37 | Phase 1 in parallel with consultant review 2 | Phase 1 (skeleton) starts while the consultant reviews the architecture; any objection touching P1 is fixed in the P1 PR before merge | P1 is foundation-only and low risk |

## Revisions after consultant review 2 (issue #11)

| ID | Revises | Decision |
|---|---|---|
| O-38 | P1 | Accept P1-A..P1-G: clock-driven timeouts (`Clock.wait_for`), defined `Alert.dedupe_key` with gate state rebuilt from stored alerts on start, O-35 fields on Alert, `corroboration` label (single source = "unconfirmed"), retention moved to `engine/`, `Store.alerts(tiers=...)` + `Store.stories()`, digest items stored as Alert rows, config tests isolated from real `.env` |
| O-39 | O-24 | Reference close is fixed once per session day from the first provider that returns it, its date checked against the NYSE calendar, cross-checked with a second source; a failover never changes the day's reference. Tests: stale prior-day close at 04:00 ET; failover mid-session |
| O-40 | O-24 | Price-only moves are held for one confirm poll and checked against the other watched tickers; 3+ moving together = one grouped alert counted once against the budget. Ladder steps >=7% and confirmed critical news are exempt from the hourly cap |
| O-41 | dedupe | Tests for no duplicate alerts after restart, after wake while a move persists, and for earnings spanning after-hours into pre-market |
| O-42 | O-13 | Enrichment (outlet count lookup) also triggers when severity >= 7 and N >= 40, so aggregator-only heavy news is not missed |
| O-43 | O-26 | Network gate: if all providers fail at once, treat it as "offline", do not trip per-provider breakers, resume immediately when connectivity returns; test it |
| O-44 | plan | Re-sequence: P6a price gates runs in parallel with P4/P5; P8 split into P8a (engine runtime + REST) and P8b (SSE, feed, Docker); replay harness before Mongo in P9 |
| O-45 | O-32 | Recorder scrubs all secrets including the `SEC_USER_AGENT` header (Danny's name/email) |
| O-46 | cuts | Cut from MVP: Twelve Data, GDELT (Google News RSS stays for outlet counts), earnings-calendar adapter, potion embedder, story-source cap special case, hypothesis bus state machine, re-summarising on move buckets, launchd script. Kept: aiolimiter (quotas), pandas_market_calendars (holiday correctness), a minimal replay compare script (D-14 "change 4% to 3%, replay, compare"). D-05 still met: prices Finnhub -> Alpaca -> yfinance; news Finnhub + EDGAR + RSS |
| O-47 | D-17 reading | Interrupt window = UK work hours (default Mon-Fri 09:00-18:00 London), whatever the US session; anything outside goes to the digest, delivered at the start of the next work window and on wake. Flagged for Danny |
| O-48 | docs | Fix ARCH/plan text still using `move_day` for the early bar (O-35) and drop the per-phase plan requirement (O-36) |
| O-49 | O-40 | Ladder steps >=7% and confirmed critical news are exempt from both the hourly and the daily alert cap | A 10% move must never be silenced (Danny cares about money moves) |
| O-50 | planner gaps | Confirmed: market-wide = 2 other watched tickers each past 0.75x trigger, same direction, within 10 min; provisional reference close on first run holds price-only alerts until a dated close arrives; no `early_bar_lookback_min` for the MVP; where O-24 and O-40 differ on market-wide budget, O-40 wins | Planner report after review 2 |
| O-51 | ladder dedupe | Ladder dedupe key = `{kind}|{ticker}|ladder:{level}|{direction}|arm:{n}|{session_day}`; `n` increments each time the move re-arms below 3%, so re-armed alerts are allowed (ARCH 10.3) | Phase 1 review, PR #12 |
| O-52 | story dedupe | Story alert dedupe key = `{kind}|{story_id}|{tier}` with no session_day, so a story spanning after-hours into pre-market alerts once (O-41) | Phase 1 review, PR #12 |
| O-53 | P2 deviations | Accepted: httpx added in P2 (recorder/replay need it), `FailoverChain` keyed by any hashable need, `QuotaCounter(clock=...)`, `[network]` config section, no split of PR #13 despite ~3,400 lines incl. tests (one coherent reliability kit) | Builder report, PR #13 |
| O-54 | P8a note | When wiring the engine, pass `NetworkGate(hosts=...)` so providers sharing a host (finnhub quotes and finnhub news) count as one host | P2 re-review |
| O-55 | P7 deviations | Accepted: PR #14 not split (~3,300 lines incl. tests, one coherent summariser+bus unit); `anthropic>=2.22`; extra `[summariser]` keys; `SummaryCache` persists in local SQLite; budget days/months in UTC (matches Anthropic); 26-30 words flagged `trimmed`, over 30 cut. Composer codes against read-only protocols for P3/P6a types and is reconciled when those merge | Builder report, PR #14 |
| O-56 | P4 deviations | Accepted: corroboration = CONFIRMED (primary source or two major newsrooms) / MULTI_SOURCE (two lesser outlets) / SINGLE_SOURCE ("unconfirmed"); P4 owns `providers/base.py`, `providers/http.py`, `providers/parsing.py` and P3 rebases onto them; extra outlet aliases; AP wire copies credited to AP; PR #15 not split; `feedparser` added | Builder report, PR #15 |
| O-57 | P3 deviations | Accepted: adapters take keyword-only `clock`/`calendar`; additions to P1/P2 models and config (`prev_close_date`, `ref_source`, `ref_provisional`, `extended`, three price config fields, `FailoverChain.fan_in(exclude=)`); own close cross-checked against a dated provider close (>0.5% gap = low confidence); no reference close yet = low confidence; events via `on_event` callback until the P7 bus is wired in P8a; PR #16 not split; shared provider files are P4's (O-56) | Builder report, PR #16 |
| O-58 | P4 review choices | Snippet-only mention scores 15 (tag + passing mention = 55, fails); Apple/Amazon need a company word when fruit/rainforest words appear; lookback 30 min from last successful poll, 75 min for Massive; future items kept up to 5 min ahead, beyond warned and dropped; IR per-feed watermarks in `ingest_state.cursor` | PR #15 review |
| O-59 | P3 review choices | Finnhub adapter counts its limiter per HTTP call and the limiter is shared with Finnhub news (P8a must not double-count); `yfinance_interval_s=300` paces yfinance, a paced-out call is skipped without touching the breaker; a new session day never reuses yesterday's pin; any re-pin clears confirmed levels | PR #16 review |
| O-60 | Hardening backlog | (a) news poller remembers URLs of items rejected for future timestamps so a +5 h timezone bug never surfaces as late breaking news; (b) EDGAR limiter per HTTP request | Review notes, PR #15 |
| O-61 | P5 deviations | Accepted: async `sweep(now)`; per-embedder thresholds `{t_high, t_low}` (MiniLM 0.80/0.62, untuned per O-31) plus extra clustering settings and an `ml` extra; story windows on `published_at`, outlet stats from earliest `seen_at`; `rumour`/`second_type` as article flags; clusterer classifies and takes ticker aliases (P8a passes them); late wire copies attach to recently closed stories; PR #17 not split. Danny must run `scripts/gen_embedding_fixtures.py` on his laptop to enable the two semantic merge tests | Builder report, PR #17 |
| O-62 | P6a deviations | Accepted: any alert with a `ladder_level` uses the ladder key (refines O-52, so a story that alerted at 4% can still push 7%); `Alert.members`, `Alert.hourly_cap_exempt`; config `market_wide_peer_frac=0.75`, `price_only_hold_polls=1`, `hourly_cap_exempt_ladder_pct=7`; Decider counts confirms itself; digested-story carry-over baseline = max(step when digested, current step). P6b must add `Story.first_seen_price` so `news_ref` fields are filled (O-35) | Builder report, PR #18 |
| O-63 | Digested story escalation | When a story digested outside work hours has climbed to a higher ladder step by the first poll inside the window, it pushes (ARCH 10.3 intent; a bigger money move must reach Danny). Implemented in P6b | P6a re-review note |
| O-64 | Hardening backlog | (c) active vs passive headlines for the same deal should merge (counterparty normalised via aliases); (d) earnings headlines quoting EPS vs revenue should not be split by the money guard; (e) `make install` should work when `.venv` already exists | P5 re-review, P7 review |
| O-65 | P6b deviations | Accepted: two or more tier-1 newsrooms raise headline confidence >=0.85 to 0.9 (never for hedged/rumour headlines); O-63 baseline = max(step shown in the digest, first rung 4%), replacing O-62's carry-over rule; confirmed critical news skips the 60-min per-ticker cooldown; `Story.confidence` and `Clusterer.attach` added to P5 code; a heavy overnight story stays attached to the ladder move after its 60-min window; price-only digest items have no URL | Builder report, PR #19 |
| O-66 | Digested stories | After a story has been delivered in a digest, it can still push an early-move or confirmed-critical interrupt if that condition first becomes true after the digest was delivered (new information); the same condition never re-pushes. Refines O-65 | PR #19 review |
| O-67 | Store rule | `Store.update_alert` merges delivered/digested marks and never clears them; MongoStore (P9b) must implement the same rule and the contract test covers it | PR #19 review |
| O-68 | P8a deviations | Accepted: small additions to merged code (`ScaledClock`, gz fixtures, `reserve_ok` for backfill quota, backfill skips the confirm-poll hold, `Clusterer.set_first_seen_price`, `DigestBuilder.preview`, `DigestReason.ON_DEMAND`); on wake/restart the digest goes out before live polling (prevents digest+push in the same minute, O-41); a move still active at the end of backfill is left to live polling; alerts lost by the in-memory store on restart are restored from the event log; PR #20 not split. NOT accepted: `finnhub_news` must count per HTTP call on the shared Finnhub limiter (O-59), not once per poll | Builder report, PR #20 |
| O-69 | P8b deviations | Accepted: `httpx-sse`, `rich` (and `pyyaml` for dev tests); `snapshot`/`resync` carry the subscribe-time seq; `resync` ignores the `types=` filter and is followed by a fresh `snapshot`; `ticker` events are per connection, not logged; `make docker-lint`; `feed [--url]`; the demo runs from the venv only (fixtures not in the image); sse-starlette fallback hand-tested only. Danny must build Docker once locally | Builder report, PR #21 |
| O-70 | P9a deviations | Accepted: `compare` subcommand plus `replay --compare` with `--set key=value`; built-in YAML reader for labels (JSON/TOML also accepted); replay window = first recording to last + 1 min; replays never build yfinance or read `.env`; "Claude calls" metric = distinct story versions asked; `runs/` gitignored | Builder report, PR #22 |
| O-71 | Hardening backlog | (f) gate bug: at a 3% trigger, an AAPL price-only alert and the market-wide alert fire in the same poll (a member of a market-wide group must not also get its own same-step alert); (g) the live engine writes `summaries.jsonl` so replays of real days reuse real summaries | P9a builder report |
| O-72 | Hardening backlog | (h) quiet FastAPI BrokenResourceError log noise on client disconnect; (i) a fresh `types=` stream without snapshot still gets an id so a reconnect never misses events; (j) `limit=` disabled outside tests; (k) feed backoff test and bad-JSON handling; (l) Docker healthcheck port from config; document Compose >=2.24; (m) hadolint as a dev tool with offline fallback; (n) alert payloads carry their `seq` | P8b review (non-blocking) |
| O-73 | Sequencing | P9b (Mongo) starts now in parallel with the P9a fix round; it touches only `store/` and engine wiring, not `replay/` | Saves time; low conflict risk |
| O-74 | P9b deviations | Accepted: `storage.backend="auto"` (Mongo when `MONGODB_URI` is set, else memory); `db init` (alias `init-db`); all stories drop their summary at T4 (the T3 rule for non-alerted stories is a backlog item); `DurableStore.compact()` counts in-memory rows, Mongo compacts when the outbox drains; `find_exact` checks the 72 h in-memory window (matches the story window); `MongoStore.expire()` deletes due rows itself as well as TTL; `InMemoryStore.evict_before()`, `outbox_dead` table, store closed on stop. Danny must run `pytest tests/contract -m mongo` against atlas-local or Atlas (never run against real Mongo here) | Builder report, PR #23 |
| O-75 | Core MVP complete | P1-P9b merged. From here only hardening and tests (D-22), split into two parallel PRs: H1 alert quality (gates/news/clustering) and H2 runtime and ops. Backlog: O-60, O-64, O-71, O-72, the O-74 T3 rule, plus from P9b review: engine serves the API immediately instead of waiting up to 60 s on a hanging Mongo (D-02), and kept dedupe keys survive restart | P9b approved |
| O-76 | After-hours reference | Post-market moves are measured from today's regular-session close; pre-market keeps the previous close; both stored on the alert. Added to H1 | Consultant review 3 (#24) |
| O-78 | H1/H2 merge | Where H1 (#26) and H2 (#25) contradict: alert decisions follow H1, startup/availability follows H2. Test changes allowed only to align an expectation with that rule (H2's MSFT rebuild arms -> {(4,"down",0)}); H1 tests must keep their assertions and pass with H2's startup cache present (parametrised cache empty/loaded), never by clearing the cache | Merge of main into #25 |
| O-79 | H1/H2 merge tests | H1's two startup tests are parametrised: `cache_empty` keeps H1's original asserts (recovery path still tested), `cache_loaded` asserts restore from H2's cache; every alert-decision assertion is identical in both | Applies O-78 to startup internals |
