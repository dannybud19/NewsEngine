# NewsEngine build plan

Status: Phase 2 output (planner), revised 17 Dec 2026 after consultant review 2 (issue #11, decisions O-38 to O-48). Companion to docs/ARCHITECTURE.md (read that first; section numbers below like "ARCH 10.3" point into it).

Twelve build phases (P1 to P5, P6a, P6b, P7, P8a, P8b, P9a, P9b; re-sequenced by O-44). Each one is one builder agent, one branch, one PR, roughly 300 to 1,500 lines including tests, and is testable on its own with no network. The phase sections below are the per-phase plans (O-36): a separate `docs/plans/phase-N.md` is written only if a phase is split or changed. Planner, builder and reviewer remain separate agents.

---

## 0. Rules for every phase

### 0.1 Offline by construction  [D-23]

| Rule | How it is enforced |
|---|---|
| No network in tests | `make test` runs pytest with `pytest-socket`: `--disable-socket --allow-unix-socket`. Only tests marked `integration` may open `127.0.0.1` (P8b uvicorn test, via `--allow-hosts=127.0.0.1` in `make test-integration`, which `make test` also runs) |
| Providers | tested with `respx` against recorded fixtures in `tests/fixtures/recorded/<provider>/*.json[l]`, including real error shapes (429 with `Retry-After`, 500, malformed JSON) |
| Summariser | `FakeSummariser` or `ClaudeSummariser` with a stub client; never a real key |
| Embeddings | `HashingEmbedder` / `FixtureEmbedder`; real-model tests marked `needs_model` and skipped |
| Store | `InMemoryStore`; Mongo contract tests marked `mongo` and skipped unless `MONGODB_URI` is set |
| Time | `FakeClock` only; a test fails if anything in `src/` calls the wall clock outside `clock.py` (ruff TID251 + grep test) |

### 0.2 Make targets (the CI equivalent)

```
make install     uv venv + uv pip install -e ".[dev]"   (pip fallback)
make lint        ruff check src tests && ruff format --check src tests
make typecheck   mypy src            (strict on models, taxonomy, scoring, store; lenient on adapters)
make test        pytest -q  (unit + contract(memory) + providers + api + replay, sockets disabled)
make check       lint + typecheck + test       <- what the builder and reviewer both run
make secrets     detect-secrets scan --baseline .secrets.baseline
make run         python -m newsengine serve     (P8a+)
make feed        python -m newsengine feed      (P8b+)
```

A phase passes the gate only when `make check` is green on the PR branch, the reviewer re-ran it, and every acceptance test listed for the phase exists and passes. Coverage of the new package (target 85% lines, `pytest --cov=newsengine`) is reported in the PR and is advisory: the acceptance-test lists are the gate, so builders do not write filler tests.

### 0.3 PR conventions  [D-20, D-21]

- Branch `phase-N-<slug>`; small checkpoint commits.
- PR body has three plain sections: What was built, Why (decision IDs), How (files, key functions), plus "How to try it" commands and a "Not done / known gaps" list.
- No new runtime dependency unless it is listed in ARCH 2.2; adding one needs an O-decision from the orchestrator.
- Do not touch modules owned by a later phase except to add a TODO-free stub the plan asks for.

### 0.4 Phase map  [O-44]

```
 P1 Skeleton + domain core (incl. O-38 fixes)
  |
  v
 P2 Market time + reliability kit (+ network gate) + recording
  |
  +--> P3 Price ingestion + pinned reference close --> P6a Price gates
  |                                                    (parallel with P4, P5)
  |                                                        |
  +--> P4 News ingestion --> P5 Classify + cluster ------> P6b News scoring, decide, enrich, digest
  |                                                        |
  +--> P7 Summariser, composer, bus (parallel P3..P6b) --->|
                                                           v
                                     P8a Engine runtime + REST API + fixture-day e2e
                                                           |
                                         +-----------------+-----------------+
                                         v                                   v
                          P8b SSE + terminal feed + Docker     P9a Replay runner, metrics, golden, compare
                                                                             |
                                                                             v
                                                               P9b Mongo + durable outbox + retention
```

P3 and P4 can run in parallel after P2. P6a (the false-4% surface, no news needed) starts as soon as P3 is merged and runs in parallel with P4 and P5. P7 only needs P1 and P2, so it can run in parallel with P3 to P6b. P8b and P9a can run in parallel after P8a. Replay (P9a) comes before Mongo (P9b) so the D-14 tuning tool exists even if time runs out.

| # | Phase | Est. lines (code + tests) | Depends on | Can run in parallel with |
|---|---|---|---|---|
| 1 | Skeleton and domain core | ~1,500 | none | (consultant review 2, O-37) |
| 2 | Market time, reliability kit, network gate, recording | ~1,500 | P1 | |
| 3 | Price ingestion and pinned reference close | ~1,300 | P1, P2 | P4, P7 |
| 4 | News ingestion and outlet counting | ~1,300 | P1, P2 | P3, P6a, P7 |
| 5 | Classification and clustering | ~1,300 | P1, P4 | P6a, P7 |
| 6a | Price gates | ~1,000 | P2, P3 | P4, P5, P7 |
| 6b | News scoring, decision table, enrichment, digest | ~1,200 | P5, P6a | P7 |
| 7 | Summariser, alert composer, event bus | ~1,300 | P1, P2 | P3 to P6b |
| 8a | Engine runtime, REST API, fixture-day end to end | ~1,500 | P3 to P7 | |
| 8b | SSE stream, terminal feed, Docker | ~900 | P8a | P9a |
| 9a | Replay runner, metrics, golden, compare | ~800 | P8a | P8b |
| 9b | Mongo, durable outbox, retention | ~1,300 | P8a (after P9a) | |

If time runs short, cut from the end: P9b first (the engine already runs on `InMemoryStore` + snapshot + SQLite event log), then the Mongo tiers T2 to T5 inside it. Never cut P6a, P8a or P9a.

Split seam (only if a PR runs past ~1,800 lines): the builder stops at the seam named in that phase's "Split seam" line, the orchestrator logs an O-decision, and the rest becomes a follow-up phase with its own short `docs/plans/phase-N.md` (O-36).

---

## Phase 1: Skeleton and domain core

**Goal.** A repo that installs, lints, type-checks and tests offline, with the foundation every later phase imports: config, clock (with clock-driven timeouts), models (with `Alert.dedupe_key`, the O-35 fields and corroboration), taxonomy, the Store protocol and a working `InMemoryStore` with a reusable contract test suite. Includes every consultant review 2 P1 fix (O-38: P1-A to P1-G), made in the P1 PR before merge (O-37).

**Files to create**

```
pyproject.toml  Makefile  config.toml  .env.example  .gitignore (extend)  .pre-commit-config.yaml  .secrets.baseline
src/newsengine/__init__.py  config.py  clock.py  logging.py  models.py  taxonomy.py
src/newsengine/store/__init__.py  base.py  memory.py
tests/conftest.py
tests/unit/test_config.py  test_clock.py  test_models.py  test_taxonomy.py  test_layering.py  test_no_wallclock.py
tests/contract/__init__.py  conftest.py  test_store_contract.py
```

**Interfaces it must expose**

| Symbol | Signature / content |
|---|---|
| `config.Settings` | ARCH 4.1 sections; `load_settings(toml_path: Path | None = None, **overrides) -> Settings`; secrets as `SecretStr` via `validation_alias` (`FINNHUB_API_KEY`, `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY`, `MASSIVE_API_KEY`, `SEC_USER_AGENT`, `ANTHROPIC_API_KEY`, `MONGODB_URI`); `Settings.masked_dump() -> dict` |
| `clock.Clock` | Protocol: `now()`, `wall()`, `mono()`, `async sleep(seconds)`, `async wait_for(aw, timeout) -> T` (raises `TimeoutError`, cancels `aw`) [O-38] |
| `clock.SystemClock`, `clock.FakeClock` | `FakeClock(start: datetime)`, `advance(seconds, *, sleep_gap=False) -> None` (async-aware: resolves due sleepers in time + tie order), `async run_until(t: datetime)`; `FakeClock.wait_for` is built on its own sleepers, so the timeout fires on fake time |
| `clock.sleep_until(clock, t, max_chunk=5.0)` | the only wait-for-time helper [O-30] |
| `models.*` | every model in ARCH 4.3 with tz-aware validators; `Article.url_key`; `Alert.dedupe_key` per the ARCH 4.3 key table (`price:{ticker}\|{session_day}\|ladder{level}`, `story:{ticker}\|{story_id}\|{tier}`, `mw\|{session_day}\|{direction}\|{window_start}`); `ReferenceType` with `prev_regular_close` and `story_first_seen`; `Alert.move_since_news_pct`, `news_ref_price`, `news_ref_time` [O-35]; `Corroboration` enum and `Alert.corroboration`, `Story.corroboration` [O-38]; `Story.first_seen_price`, `digested_at`, `digested_ladder_level` [O-41] |
| `taxonomy.*` | `EventType` (18 members), `TypeSpec(severity, critical, singleton, generic)`, `SPEC: dict[EventType, TypeSpec]`, `SourceTier`, `TIER_WEIGHT`, `AGGREGATORS`, `PRIMARY_WIRES`, `OUTLET_ALIASES`, `EIGHT_K_ITEM_MAP`, `VELOCITY_WINDOW`, `ROUNDUP_MIN_TICKERS` |
| `store.base.Store` | Protocol exactly as ARCH 14.1, including `alerts(..., tiers=...)` and `stories(since, ticker=None, limit=100)` [O-38]. DIGEST and DIGEST_PRIORITY items are stored as `Alert` rows |
| `store.memory.InMemoryStore` | full implementation incl. numpy `similar()`, `compact()` (generic `$unset`-like on model fields), `expire(now)` emulating TTL for ticks/bars/digests |
| `tests/contract/test_store_contract.py` | parametrised fixture `store` over backends (`memory` now; later phases add `durable`, `mongo`) |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_config.py::test_defaults_match_decisions` | built with `Settings(_env_file=None)` and a cleared env (monkeypatch), never Danny's real `.env` [O-38]: `price.trigger_pct == 4.0`, `price.early_bar_pct == 1.5`, tickers == NVDA AAPL MSFT GOOGL AMZN, `summariser.max_calls_per_day == 30`, `summariser.daily_budget_usd == 0.50`, `summariser.monthly_budget_usd == 8.0` [O-03], `api.host == "127.0.0.1"`, `alerts.critical_news_interrupts is True`, `alerts.quiet_hours_breakthrough == []`, `price.market_wide_min_tickers == 3`, `price.market_wide_window_min == 10` [O-24], `scoring.roundup_min_tickers == 3`, `scoring.velocity_window_min == 30` [O-23], `price.split_guard_pct == 40` [O-32], `alerts.hourly_cap_exempt_ladder_pct == 7` [O-40], `scoring.enrich_min_severity == 7`, `scoring.enrich_min_score == 40` [O-42], `quiet_hours.start == "09:00"`, `quiet_hours.end == "18:00"` [O-47], `providers.price.chain == ["finnhub", "alpaca", "yfinance"]` [O-46] |
| `test_config.py::test_env_overrides_toml` | `NE_PRICE__TRIGGER_PCT=5` beats the TOML value |
| `test_config.py::test_missing_secrets_do_not_crash` | settings load with no env; `finnhub_api_key is None` |
| `test_config.py::test_dotenv_with_secrets_and_stray_key_loads` | a temp `.env` with unprefixed secrets plus an unrelated key loads under `extra="forbid"` [O-38] |
| `test_config.py::test_masked_dump_hides_secrets` | a set `FINNHUB_API_KEY="sk-test-123"` never appears in `masked_dump()` or `repr(settings)` |
| `test_config.py::test_googl_aliases_present` | GOOGL aliases include GOOG, Alphabet, Google |
| `test_clock.py::test_fake_clock_resolves_sleepers_in_order` | three tasks sleeping 10, 5, 5 s wake in order 5(a), 5(b), 10 after `advance(10)` |
| `test_clock.py::test_sleep_until_chunks_at_5s` | `sleep_until(fake, now+60s)` calls `fake.sleep` 12 times with values <= 5 |
| `test_clock.py::test_sleep_until_fires_after_wall_jump` | with `advance(3600, sleep_gap=True)` a pending `sleep_until(now+30min)` completes on the next chunk |
| `test_clock.py::test_run_until_drives_discrete_events` | a loop sleeping 60 s ticks exactly 960 times from 04:00 to 20:00 under `run_until` |
| `test_clock.py::test_fake_wait_for_times_out_on_fake_time` | `wait_for(sleep(20), 8)` under FakeClock raises `TimeoutError` after `advance(8)`, with no real waiting; the inner task is cancelled [O-38] |
| `test_clock.py::test_fake_wait_for_returns_when_done_first` | |
| `test_models.py::test_naive_datetime_rejected` | `PriceQuote(observed_at=datetime(2026,12,17,14,0))` raises |
| `test_models.py::test_alert_reference_fields_required` | `Alert` without `ref_price`/`reference_type`/`ref_time` fails; a `news_and_move` or `early_move` alert without `move_since_news_pct`, `news_ref_price`, `news_ref_time` fails [O-24, O-35, O-38] |
| `test_models.py::test_dedupe_key_formats` | price, story and market-wide alerts produce exactly the ARCH 4.3 keys; same inputs give the same key [O-38] |
| `test_models.py::test_corroboration_values` | `Corroboration` has `confirmed` and `single_source`; default for a story-based alert must be set explicitly [O-38] |
| `test_taxonomy.py::test_eighteen_types` | `len(EventType) == 18`; every type has a `TypeSpec` |
| `test_taxonomy.py::test_critical_set` | critical == {TAKEOVER_TARGET, GOV_ACTION, GUIDANCE, EXEC_EXIT} |
| `test_taxonomy.py::test_primary_wires_weight_zero` | `TIER_WEIGHT[SourceTier.PRIMARY] == 0` [O-23] |
| `test_taxonomy.py::test_8k_map` | `"2.02" -> EARNINGS`, `"1.05" -> SECURITY_INCIDENT`, `"1.01" -> BIG_DEAL` |
| `test_layering.py::test_lower_layers_do_not_import_higher` | AST walk over `src/newsengine` against the layer table in ARCH 2.1 (retention in `engine/`, O-38) |
| `test_no_wallclock.py::test_no_wall_clock_outside_clock_py` | grep `src/` for `datetime.now(`, `utcnow(`, `time.time(`, `time.monotonic(`, `asyncio.sleep(`, `asyncio.wait_for(`, `asyncio.timeout(`, `.time()` on a loop (`loop.time(`), `call_later(`; only `clock.py` (and later `feed/`) allowed [O-38] |
| `test_store_contract.py::test_latest_roundtrip` | `set_latest` then `latest` and `all_latest` |
| `test_store_contract.py::test_upsert_article_returns_new_flag` | first True, second False, same `_id` |
| `test_store_contract.py::test_find_exact_by_each_key` | provider id, url_key, title_key each find the article |
| `test_store_contract.py::test_similar_filters_ticker_and_time` | 3 NVDA articles + 1 AAPL + 1 old NVDA; `similar("NVDA", v, since)` returns only recent NVDA, sorted by cosine desc, `k` respected |
| `test_store_contract.py::test_add_alert_dedupe` | second `add_alert` with the same `dedupe_key` returns False |
| `test_store_contract.py::test_alerts_after_seq_pagination` | `after_seq` and `limit` page correctly |
| `test_store_contract.py::test_alerts_filter_by_tiers` | INTERRUPT, DIGEST_PRIORITY and DIGEST rows stored; `alerts(tiers=[DIGEST, DIGEST_PRIORITY])` returns only the digest rows [O-38] |
| `test_store_contract.py::test_stories_since_and_ticker` | `stories(since, ticker="NVDA", limit=2)` filters by `last_seen >= since` and ticker, newest first, limit respected; `ticker=None` returns all tickers [O-38] |
| `test_store_contract.py::test_compact_unsets_fields_keeps_forever_fields` | compact articles T0->T1 with `["snippet", "embedding"]`; `url`, `headline`, `one_line` remain |
| `test_store_contract.py::test_expire_emulates_ttl` | ticks older than 14 d gone after `expire(now)`; bars with `expire_at < now` gone; 1d bars (no `expire_at`) stay |

**Depends on.** Nothing.

**Out of scope.** Any provider, HTTP, market calendar, scoring logic, FastAPI, Mongo, SQLite, Docker, the retention job (P9b, `engine/retention.py`). `logging.py` is setup only (no log shipping).

**Split seam.** None needed.

---

## Phase 2: Market time, reliability kit, network gate, recording

**Goal.** Everything a poller needs that is not provider-specific: NYSE calendar with early closes and DST, the interrupt window (UK work hours, O-47), circuit breaker, per-provider limiter (clock-safe) and persisted daily quotas, retry policy on the Clock, the network gate (O-43), the failover chain with stale-data failover and sticky fallback, session cadences, and the HTTP recorder/replayer with secret and User-Agent scrubbing (O-45).

**Files to create**

```
src/newsengine/market/__init__.py  calendar.py  sessions.py  quiet.py
src/newsengine/reliability/__init__.py  errors.py  breaker.py  limiter.py  retry.py  netgate.py  chain.py
src/newsengine/scheduling.py  localdb.py
src/newsengine/recording/__init__.py  recorder.py  replay.py
tests/unit/market/test_calendar.py  test_sessions.py  test_quiet.py
tests/unit/reliability/test_breaker.py  test_limiter.py  test_retry.py  test_netgate.py  test_chain.py
tests/unit/test_scheduling.py  test_localdb.py
tests/unit/recording/test_recorder.py  test_replay_transport.py
tests/fakes/providers.py   (ScriptedProvider: steps ok(data) | raise X | stale(data) | delay(s))
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `market.calendar.MarketCalendar` | Protocol in ARCH 5; impls `PandasMarketCalendar(precompute_days=400)`, `StaticCalendar` (2026 and 2027 holidays and early closes hard-coded from research 06) |
| `market.sessions.session_at(cal, t) -> Session`, `is_extended(session) -> bool` | |
| `market.quiet.QuietHours(cfg)` | the O-47 interrupt window: `is_quiet(t)` (True outside UK work hours, whatever the US session), `work_start_crossed(prev, now)` |
| `reliability.errors` | `ProviderError`, `TransientError` (with `is_connect: bool` for connect/DNS failures), `RateLimited(retry_after)`, `AuthError`, `BadData`, `StaleData`, `AllProvidersFailed`, `Offline`, `BreakerOpen`, `classify_http(response_or_exc) -> ProviderError` |
| `reliability.breaker.CircuitBreaker(clock, fail_threshold=5, base_cooldown=30, max_cooldown=900)` | `allow() -> bool`, `record_success()`, `record_failure()`, `trip(retry_after: float | None)`, `state` |
| `reliability.limiter.ProviderLimiter(rate, period, clock)` | `async __aenter__`, `has_capacity()`; aiolimiter under `SystemClock`, pass-through under `FakeClock` [O-38, O-46] |
| `reliability.limiter.QuotaCounter(localdb, provider, daily_limit, reserve_pct=0.10)` | `try_consume(n=1, *, reserve_ok=False) -> bool`, `used`, `left`; resets at UTC midnight using an injected clock |
| `reliability.retry.retry_policy(cfg, clock) -> AsyncRetrying` | transient only; `sleep=clock.sleep`; stop = 3 attempts or 20 s measured on `clock.mono()` [O-38] |
| `reliability.netgate.NetworkGate(clock, bus_cb, probe, probe_interval_s=10)` | `observe_cycle(results: list[tuple[str, Exception | None]])`; `offline: bool`; `async wait_online()`; while offline breakers are not fed [O-43] |
| `reliability.chain.FailoverChain[P]` | `__init__(providers, *, clock, breakers, limiters, quotas, netgate, sticky_s=300)`; `async call(op, need: Capability) -> tuple[T, str]`; `async fan_in(op, need, n=2) -> list[tuple[T, str]]`; `status() -> list[ProviderStatus]` |
| `scheduling.Cadence` | `interval_for(session, t) -> timedelta`; `next_due(now, session, rng) -> datetime` (0 to 20% jitter from seeded `random.Random`) |
| `scheduling.run_periodic(clock, job, cadence, calendar)` | loop using `sleep_until` |
| `localdb.LocalDB(path | ":memory:")` | opens SQLite with `journal_mode=WAL`, creates tables `quota`, `bus_events`, `outbox`, `kv`; `async execute/fetch` via `asyncio.to_thread` |
| `recording.recorder.Recorder(dir, clock, provider)` | `httpx` response event hook; `record_exchange(...)`; `scrub(url, params, headers)` |
| `recording.replay.ReplayTransport(recordings: Path | list[dict], clock)` | `httpx.AsyncBaseTransport`; returns latest recorded response with `ts <= clock.now()` for the same `(provider, path, scrubbed params)`; recorded errors replay as errors; no match -> 503 |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_calendar.py::test_christmas_eve_2026_early_close` | 24 Dec 2026 regular hours 14:30 to 18:00 UTC (09:30 to 13:00 ET); extended ends 17:00 ET |
| `test_calendar.py::test_christmas_2026_closed` | `is_trading_day(2026-12-25) is False`; `session_at` all day == CLOSED |
| `test_calendar.py::test_weekend_closed` | Sat 19 Dec 2026 CLOSED |
| `test_calendar.py::test_previous_regular_close_over_holiday` | at 2026-12-28 05:00 ET the reference close is 24 Dec 13:00 ET |
| `test_calendar.py::test_static_and_pandas_agree_2026_2027` | both impls give identical `regular_hours` for every day of 2027 (skipped if pandas_market_calendars import fails) |
| `test_sessions.py::test_session_boundaries` | 03:59 ET CLOSED, 04:00 PRE, 09:30 REGULAR, 16:00 POST, 20:00 CLOSED |
| `test_sessions.py::test_dst_mismatch_march_2027` | on 15 Mar 2027 the open is 13:30 UK; on 29 Mar 2027 it is 14:30 UK |
| `test_sessions.py::test_dst_mismatch_autumn_2027` | on 1 Nov 2027 the open is 13:30 UK; on 8 Nov 2027 14:30 UK |
| `test_quiet.py::test_default_work_hours` | Thu 17 Dec 2026 10:00 London not quiet; 21:00 London quiet; Sat 12:00 quiet |
| `test_quiet.py::test_work_start_crossed_once` | crossing 09:00 London is detected once; DST Sunday handled |
| `test_quiet.py::test_window_ignores_us_session` | Thu 17 Dec 2026 15:00 UK (US regular session) not quiet; 19:00 UK (US regular session still open) quiet; 08:30 UK (US pre-market) quiet [O-47] |
| `test_breaker.py::test_opens_after_five_failures_and_half_opens` | advancing FakeClock 30 s allows one probe; failure doubles cooldown to 60 s |
| `test_breaker.py::test_429_trips_with_retry_after` | `trip(120)` stays open 120 s |
| `test_limiter.py::test_quota_persists_across_instances` | consume 10 on one `QuotaCounter`, new instance on the same `LocalDB` sees `used == 10` |
| `test_limiter.py::test_reserve_kept_for_backfill` | normal calls refused at 90% used; `reserve_ok=True` allowed |
| `test_limiter.py::test_quota_resets_utc_midnight` | |
| `test_limiter.py::test_limiter_never_blocks_under_fake_clock` | 1,000 acquisitions under FakeClock complete without advancing time [O-38] |
| `test_retry.py::test_transient_retried_3_times_then_raised` | |
| `test_retry.py::test_auth_and_429_not_retried` | |
| `test_retry.py::test_retry_waits_on_fake_clock` | backoff sleeps go through `FakeClock.sleep`; the 20 s stop is measured on fake time; the test takes < 1 s real time [O-38] |
| `test_netgate.py::test_all_connect_errors_enter_offline_without_tripping_breakers` | every provider in every chain raises a connect error in one cycle -> `offline=True`, all breakers stay CLOSED, failure counters unchanged [O-43] |
| `test_netgate.py::test_thirty_minutes_offline_recovers_within_60s` | FakeClock 15:00 UK, network down 30 min (scripted connect errors), then up: first good quote within 60 s of the network returning, all breakers CLOSED, one `offline` and one `online` status event [O-43] |
| `test_netgate.py::test_one_provider_down_is_not_offline` | one provider with connect errors, others ok -> normal breaker path |
| `test_chain.py::test_primary_429_fails_over_in_one_call` | ScriptedProvider A raises `RateLimited(30)`, B ok -> result from B, A breaker open |
| `test_chain.py::test_stale_data_triggers_failover` | A returns `StaleData`, B ok -> B used [O-26] |
| `test_chain.py::test_sticky_fallback_5_minutes` | after failover, A healthy again: still B until FakeClock +300 s, then A |
| `test_chain.py::test_skips_provider_without_capability` | |
| `test_chain.py::test_all_failed_raises_all_providers_failed` | |
| `test_chain.py::test_fan_in_returns_top_two_healthy` | A down -> fan_in returns B and C |
| `test_chain.py::test_quota_exhausted_skips_provider` | |
| `test_scheduling.py::test_no_polls_when_closed` | Cadence for price returns None on 25 Dec 2026 |
| `test_scheduling.py::test_jitter_deterministic_with_seed` | same seed, same sequence of due times |
| `test_recorder.py::test_secrets_scrubbed` | URL `?token=abc&symbol=NVDA` and header `X-Finnhub-Token`, `APCA-API-KEY-ID`, `Authorization` never appear in the written line; `symbol=NVDA` kept; a `User-Agent` of `"NewsEngine Jane Doe jane@example.com"` is written as `"NewsEngine <redacted>"` and the configured `SEC_USER_AGENT` string appears nowhere in the file [O-45] |
| `test_recorder.py::test_records_errors_and_latency` | 429 and 500 lines written with status |
| `test_recorder.py::test_one_file_per_provider_per_utc_day` | |
| `test_replay_transport.py::test_returns_latest_known_not_future` | records at 14:00 and 14:05; clock 14:03 -> 14:00 body; clock 13:59 -> 503 |
| `test_replay_transport.py::test_replays_recorded_429` | |
| `test_localdb.py::test_wal_mode_enabled` | `PRAGMA journal_mode` returns `wal` for a file DB |

**Depends on.** P1.

**Out of scope.** Real provider adapters; the supervisor and wake detector (P8a, which reuses `NetworkGate`); EventLog logic (P7 uses the `bus_events` table); outbox draining (P9b).

**Split seam.** `recording/` can move to P3 if needed.

---

## Phase 3: Price ingestion and pinned reference close

**Goal.** Live-shaped price data with failover: three adapters (Finnhub, Alpaca, yfinance; Twelve Data cut by O-46), the price service with cross-checks, the poller on the 04:00 to 20:00 ET cadence, the `PriceBook` (reference close pinned once per session day per O-39, `move_day`, `price_at()` for `move_since_news`, confirmation, freshness, extended label, disagreement) and bar rollups.

**Files to create**

```
src/newsengine/providers/__init__.py  base.py  http.py
src/newsengine/providers/price/__init__.py  finnhub.py  alpaca.py  yfinance.py
src/newsengine/prices/__init__.py  service.py  book.py  poller.py  rollup.py
tests/fixtures/recorded/finnhub/quote_*.json  alpaca/snapshots_*.json  alpaca/bars_*.json  yfinance/quote_*.json
tests/providers/price/test_finnhub.py  test_alpaca.py  test_yfinance.py
tests/unit/prices/test_service.py  test_book.py  test_poller.py  test_rollup.py
```

Fixtures are hand-written from the documented response shapes in research 01 (Finnhub `c, d, dp, h, l, o, pc, t`; Alpaca `latestTrade, latestQuote, minuteBar, dailyBar, prevDailyBar`; yfinance dict with `regularMarketPrice, preMarketPrice, postMarketPrice, regularMarketPreviousClose`). Mark them `synthetic` in a README so Danny replaces them with real recordings later.

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `providers.base` | `Capability`, `Provider`, `PriceProvider`, `NewsProvider`, `OutletEnricher` Protocols (ARCH 7.1) |
| `providers.http.make_client(name, settings, recorder: Recorder | None, transport=None) -> httpx.AsyncClient` | timeouts `Timeout(10, connect=5)`, recorder hook, injectable transport (respx or `ReplayTransport`) |
| `FinnhubPrice(client, api_key)`, `AlpacaPrice(client, key_id, secret)` | `get_quotes`, `get_bars` where supported; `PriceQuote.prev_close_date` set only when the provider dates it (Alpaca `prevDailyBar.t`), else None |
| `YFinancePrice(fetch_fn: Callable[[list[str]], dict] | None = None)` | default `fetch_fn` lazily imports `yfinance` (extra `yahoo`) and runs in `asyncio.to_thread`; missing extra -> provider disabled with a log line |
| `prices.service.PriceService(chain, clock, book)` | `async poll(tickers) -> list[PriceQuote]` (chain call, optional cross-check on a fresh secondary once per N polls, sets disagreement flag); `async reconcile_prev_close(tickers)` daily |
| `prices.book.PriceBook(calendar, cfg)` | `update(quote) -> PriceState`; `state(ticker) -> PriceState` (`price, ref_price, ref_time, ref_source, ref_provisional, reference_type, move_day, confirmed_levels, session, session_day, extended, confidence, freshness, age_s, provider`); `pin_reference(ticker, session_day, candidates)` implementing ARCH 7.2 steps 1 to 4 [O-39]; `price_at(ticker, t) -> float | None` (last price at or before `t`, history kept 72 h); `move_since(ticker, t, window_min=60) -> float` (max abs move vs `price_at(t)` over the window) [O-35]; `latest_views() -> list[LatestPrice]`; `to_snapshot()/from_snapshot()` |
| `prices.poller.PricePoller(service, store, calendar, cadence)` | `async tick(now)`, `next_due(now)` |
| `prices.rollup` | `ticks_to_bars(ticks, res) -> list[PriceBar]`, `bars_to_bars(bars, res)`, deterministic `_id`, `expire_at` per ARCH 14.4 |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_finnhub.py::test_parses_quote` | respx `GET https://finnhub.io/api/v1/quote?symbol=NVDA` -> `PriceQuote(price=c, prev_close=pc, observed_at=UTC from t, source="finnhub")` |
| `test_finnhub.py::test_429_maps_to_rate_limited_with_retry_after` | |
| `test_finnhub.py::test_zero_quote_is_bad_data` | Finnhub returns `c=0, t=0` for unknown symbols -> `BadData` |
| `test_finnhub.py::test_token_sent_as_header_not_recorded` | request carries the key; the recorder line does not |
| `test_alpaca.py::test_one_call_for_five_symbols` | exactly one respx route hit; five quotes; `prev_close == prevDailyBar.c` |
| `test_alpaca.py::test_empty_outside_iex_hours_is_stale` | snapshot with `latestTrade.t` from yesterday -> `StaleData` |
| `test_yfinance.py::test_premarket_price_used_in_pre_session` | fake `fetch_fn` with `preMarketPrice`; at 06:00 ET quote uses it with `session=PRE`, `is_extended=True` |
| `test_yfinance.py::test_missing_extra_disables_provider` | import failure -> provider reports no capabilities, no crash |
| `test_service.py::test_finnhub_down_alpaca_used` | respx: Finnhub 500 x3, Alpaca ok -> quotes from `alpaca` |
| `test_service.py::test_disagreement_marks_low_confidence` | Finnhub `move_day` 4.2%, Alpaca 3.6% -> `confidence == "low"` [O-26] |
| `test_service.py::test_frozen_primary_fails_over` | Finnhub returns identical `t` for 5 polls while Alpaca moves -> `StaleData`, chain uses Alpaca |
| `test_service.py::test_prev_close_mismatch_logged` | reconcile with 0.7% gap -> warning event and flag |
| `test_book.py::test_move_day_vs_previous_regular_close` | ref = 24 Dec 2026 close on 28 Dec pre-market; `reference_type == "prev_regular_close"` [O-24] |
| `test_book.py::test_stale_prior_day_close_at_0400_et` | the day after a +5% close (our own last regular tick recorded), Finnhub still returns the day-before `pc` at 04:00 ET: the pinned reference is the dated / own close, `move_day` near 0, no level confirmed [O-39] |
| `test_book.py::test_failover_mid_session_keeps_reference` | Finnhub -> Alpaca failover at 11:00 ET with a 0.4% `pc` gap while the move is 3.8%: `ref_price` and `ref_source` unchanged, no level confirmed [O-39] |
| `test_book.py::test_reference_pinned_once_per_session_day` | re-pinned at 04:00 ET next session day, not before; snapshot round-trip keeps the pinned value |
| `test_book.py::test_undated_close_is_provisional` | first run with only an undated `pc`: `ref_provisional=True`, `confidence="low"`; replaced once a dated close arrives [O-39] |
| `test_book.py::test_price_at_and_move_since` | prices 100 at 14:00, 101 at 14:05, 101.8 at 14:20: `price_at(14:03) == 100`, `move_since(14:03, 60) == 1.8` [O-35] |
| `test_book.py::test_confirmation_needs_two_polls` | 4.1% once -> not confirmed; twice -> confirmed |
| `test_book.py::test_extended_confirmation_needs_three_minutes` | in POST two polls 60 s apart not confirmed; 3 min apart confirmed |
| `test_book.py::test_extended_label_and_low_confidence` | [D-16, O-21] |
| `test_book.py::test_freshness_transitions` | REGULAR FRESH -> STALE after 2 x interval -> DEAD after 10 min; CLOSED always FRESH |
| `test_book.py::test_all_providers_down_keeps_last_price_stale` | [D-02] |
| `test_book.py::test_snapshot_roundtrip` | |
| `test_poller.py::test_polls_only_between_0400_and_2000_et` | FakeClock across a day: 960 Finnhub polls at 60 s, 0 on 25 Dec |
| `test_poller.py::test_ticks_and_latest_written_to_store` | |
| `test_rollup.py::test_ohlcv_from_ticks` | open first, close last, high/low, n |
| `test_rollup.py::test_rollup_idempotent` | running twice yields identical bars, same `_id` |
| `test_rollup.py::test_expire_at_per_resolution` | 1m +14 d, 5m +31 d, 1h +92 d, 1d none |

**Depends on.** P1, P2.

**Out of scope.** Price-based alert decisions, split guard, ladder (P6a); backfill orchestration (P8a uses `get_bars`); WebSocket streams (v2).

**Split seam.** `rollup.py` can move to a follow-up.

---

## Phase 4: News ingestion and outlet counting

**Goal.** Normalised, relevant, deduplicated news from the O-34 sources with primaries always polled, the media chain fanned in from the top 2 healthy providers, the on-demand Google News RSS enricher (GDELT and the earnings-calendar adapter cut by O-46), the single `count_outlets()` used by scoring and clustering, and `corroboration()` (O-38).

**Files to create**

```
src/newsengine/providers/news/__init__.py  finnhub.py  edgar.py  ir_rss.py  massive.py  yahoo_rss.py  google_news.py
src/newsengine/news/__init__.py  normalise.py  relevance.py  outlets.py  poller.py
tests/fixtures/recorded/finnhub_news/*.json  edgar/getcurrent_8k.atom  edgar/submissions_nvda.json
tests/fixtures/recorded/ir_rss/nvda.xml  amzn.xml  massive_news/*.json  yahoo_rss/*.xml  google_news/*.xml
tests/providers/news/test_finnhub_news.py  test_edgar.py  test_ir_rss.py  test_massive.py  test_yahoo_rss.py  test_enrichers.py
tests/unit/news/test_normalise.py  test_relevance.py  test_outlets.py  test_poller.py
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| Media adapters `FinnhubNews`, `MassiveNews`, `YahooRss` | `NewsProvider.get_news(tickers, since, until)` returning `NewsItem` with `snippet` only (no body), `outlet_label` |
| `EdgarFilings(client, user_agent, ciks)` | `get_news(...)`: 8-K items mapped via `taxonomy.EIGHT_K_ITEM_MAP` into `NewsItem.extra["event_type"]`, Form 4 -> INSIDER, `source_kind="filing"`; sends `User-Agent` from config, `Accept-Encoding: gzip, deflate`; limiter <= 10 req/s |
| `IrRss(client, feeds: dict[str, list[str]])` | `source_kind="company"` |
| `GoogleNews` | `OutletEnricher.outlets_for(query, since)` |
| `news.normalise` | `canonical_url(url) -> str`, `url_key(url) -> str`, `normalise_title(t) -> tuple[str, TitleFlags]`, `title_key(outlet_id, title_norm, d)`, `parse_ts(value, fmt_hint) -> datetime`, `to_article(item, clock) -> Article | None` (None for > 5 min future timestamps) |
| `news.relevance.RelevanceGate(tickers_cfg)` | `score(item) -> dict[ticker, int]`; `primary_tickers(item) -> list[str]`; `is_roundup(item) -> bool` (>= 3 watched tickers or roundup patterns) |
| `news.outlets` | `outlet_key(item) -> str | None` (publisher field, RSS source, eTLD+1 of canonical URL via a bundled suffix snapshot, aliases, aggregators -> None unless original); `count_outlets(articles, story_first_seen, window=VELOCITY_WINDOW) -> OutletCount(weighted, velocity, tier1_in_window, distinct_total, has_primary_source, outlets)`; `corroboration(count: OutletCount) -> Corroboration` (`confirmed` if `has_primary_source` or `distinct_total >= 2`, else `single_source`) [O-38] |
| `news.poller.NewsPoller(primaries, media_chain, store, relevance, clock, cadences)` | `async tick(now) -> list[Article]` new relevant articles (exact-dedupe done here via `store.find_exact`), updates watermarks in `ingest_state` |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_finnhub_news.py::test_parses_company_news_and_dedupes_by_id` | two polls returning the same `id` produce one item |
| `test_finnhub_news.py::test_market_news_uses_min_id` | second call sends `minId` |
| `test_edgar.py::test_user_agent_header_required` | missing `SEC_USER_AGENT` disables the adapter (logged), never sends a request without it |
| `test_edgar.py::test_8k_item_202_is_earnings_primary` | `source_kind == "filing"`, `event_type == EARNINGS`, ticker from CIK |
| `test_edgar.py::test_form4_is_insider` | |
| `test_edgar.py::test_filters_to_watched_ciks` | other companies in the getcurrent Atom ignored |
| `test_ir_rss.py::test_amazon_feed_parsed_as_company_source` | |
| `test_massive.py::test_multi_ticker_tags_and_publisher` | `tickers` and `publisher.name` carried into item |
| `test_yahoo_rss.py::test_outlet_derived_from_link` | |
| `test_enrichers.py::test_google_news_sources_become_outlets` | RSS `<source url=...>` domains map through `outlet_key()` |
| `test_enrichers.py::test_google_news_429_backs_off_one_hour` | breaker open 3600 s |
| `test_normalise.py::test_canonical_url_cases` | strips `utm_*`, `fbclid`, `gclid`, `guccounter`, `.tsrc`; keeps `id=123`; sorts params; drops fragment; `http://www.reuters.com/x/` == `https://reuters.com/x`; AMP forms collapse |
| `test_normalise.py::test_title_prefixes_and_flags` | `UPDATE 2-`, `CORRECTED-`, `(Reuters) -`, ` - Yahoo Finance`, `(NASDAQ:NVDA)`, `$NVDA` stripped; `is_update`, `is_correction` set |
| `test_normalise.py::test_future_timestamp_rejected` | published 6 min ahead of FakeClock -> None + log; 4 min ahead accepted [O-32] |
| `test_normalise.py::test_no_body_stored` | provider payload with a 5,000-char `content` yields `snippet` <= 400 chars and no body field [O-32] |
| `test_normalise.py::test_timestamp_formats` | unix, RFC3339, RFC822, AV `YYYYMMDDTHHMMSS` all to UTC |
| `test_relevance.py::test_alphabet_headline_matches_googl` | "Alphabet shares fall..." scores >= 60 for GOOGL; a GOOG-tagged item matches GOOGL [O-32] |
| `test_relevance.py::test_roundup_three_tickers` | item tagged NVDA, MSFT, AAPL -> roundup, routed, relevance < 60 [O-23] |
| `test_relevance.py::test_apple_fruit_not_relevant` | "Apple harvest hits record" from a keyword source without ticker tag < 60 |
| `test_outlets.py::test_reuters_scenario` | Reuters on reuters.com + Yahoo copy (provider Reuters) + 3 AP-wire local sites + 1 Business Wire + 1 CNBC -> outlets {reuters, ap, cnbc}, `has_primary_source` True, Business Wire adds 0 weight [O-23] |
| `test_outlets.py::test_window_30_minutes` | an outlet first seen at +31 min is in `distinct_total` but not in `weighted` |
| `test_outlets.py::test_velocity_values` | W 1.0 -> V 0.39, W 2.0 -> 0.63 (k=2.0) |
| `test_outlets.py::test_aggregator_not_counted` | finnhub.io, news.google.com, msn.com excluded |
| `test_outlets.py::test_corroboration_single_source` | one unknown domain only -> `single_source`; plus an 8-K -> `confirmed`; two distinct outlets -> `confirmed` [O-38] |
| `test_poller.py::test_primaries_always_polled` | EDGAR and IR polled even when media chain healthy |
| `test_poller.py::test_fan_in_top_two` | Finnhub news 500 -> Massive and Yahoo both polled that cycle [O-26] |
| `test_poller.py::test_exact_duplicates_across_providers_stored_once` | same canonical URL via Finnhub and Yahoo -> one article, two provider ids |
| `test_poller.py::test_watermark_advances_only_on_success` | |

**Depends on.** P1, P2. (Uses `providers/base.py` and `providers/http.py` from P3; if P3 is not merged yet, the P4 builder creates them exactly per ARCH 7.1 and P3 rebases.)

**Out of scope.** Event-type classification beyond EDGAR item mapping (P5); clustering (P5); deciding when to call the enricher (P6b). Marketaux and Alpha Vantage (rejected for polling, O-34). GDELT and the earnings calendar (cut, O-46).

**Split seam.** `google_news.py` can move to P6b.

---

## Phase 5: Classification and clustering

**Goal.** Turn relevant articles into per-ticker stories: rule classifier, embedders, the three-layer online clusterer with hard guards and windows, story statistics via `count_outlets()`, and `Store.similar()` on the semantic path.

**Files to create**

```
src/newsengine/classify/__init__.py  rules.py
src/newsengine/cluster/__init__.py  embedder.py  shingles.py  guards.py  clusterer.py
scripts/gen_embedding_fixtures.py
tests/fixtures/embeddings/README.md   (vectors added by Danny; tests skip until present)
tests/unit/classify/test_rules.py
tests/unit/cluster/test_embedder.py  test_shingles.py  test_guards.py  test_clusterer.py  test_merge_cases.py
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `classify.rules.classify(article, primary=False) -> Classification(event_type, confidence, rumour, second_type)` | research 03 table 3.3; primary sources confidence 0.95 |
| `cluster.embedder.Embedder` | Protocol `name`, `dim`, `semantic: bool`, `encode(texts) -> np.ndarray` (L2-normalised) |
| `HashingEmbedder(dim=384)`, `MiniLMEmbedder`, `FixtureEmbedder(path)` (potion/Model2Vec cut, O-46) | `make_embedder(cfg) -> Embedder` falls back to `HashingEmbedder` with one warning if the extra is missing |
| `cluster.shingles` | `shingles(text, n)`, `jaccard(a, b)` |
| `cluster.guards` | `hard_conflict(a, b) -> str | None` (reason), `parse_money()`, `fiscal_periods()`, `direction()`, `counterparty()` |
| `cluster.clusterer.Clusterer(store, embedder, cfg, clock)` | `async ingest(articles: list[Article]) -> list[StoryUpdate]` (batch sorted by `published_at`, encode once via `asyncio.to_thread`, per ticker `assign`, update story stats with `count_outlets`, persist); `async load_active(now)`; `sweep(now)` closes stories past lifespan |
| `StoryUpdate` | `story, is_new, added_article_ids, changed_fields` (the input to scoring in P6b); story stats include `corroboration` from `news.outlets.corroboration()` |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_rules.py::test_core_types` | parametrised headlines: "Nvidia CFO Colette Kress to resign" -> EXEC_EXIT; "US bans Nvidia H20 exports to China" -> GOV_ACTION; "Microsoft cuts full-year guidance" -> GUIDANCE; "Apple Q1 results beat estimates" -> EARNINGS; "Amazon to acquire iRobot for $1.7 billion" -> MA_ACQUIRER; "Alphabet agrees to be acquired" -> TAKEOVER_TARGET |
| `test_rules.py::test_negative_patterns_first` | "Is NVDA a buy?" -> OPINION; "Why Nvidia stock is down today" -> PRICE_EXPLAINER; "Nvidia earnings preview: what to expect" -> OPINION |
| `test_rules.py::test_hedge_lowers_confidence_and_sets_rumour` | "Amazon reportedly in talks to buy Peloton" confidence 0.85 x 0.7, `rumour=True` |
| `test_rules.py::test_primary_source_confidence` | 8-K item 2.02 article -> 0.95 |
| `test_embedder.py::test_hashing_deterministic_and_normalised` | |
| `test_embedder.py::test_missing_model_falls_back_with_warning` | `embedder="minilm"` without the extra -> HashingEmbedder, warning logged, `semantic is False` |
| `test_guards.py::test_each_guard_both_directions` | research 04 section 6 table rows: type, period (Q2 vs Q3), money ($2B vs $20M), direction (rises vs falls), counterparty (Peloton vs iRobot) |
| `test_guards.py::test_money_parsing_equivalence` | "$490M" == "$490 million" == "$0.49 billion" |
| `test_guards.py::test_percent_alone_never_conflicts` | "up 3%" vs "up 4%" no conflict |
| `test_merge_cases.py::test_should_merge_lexical_and_type_rule` | research 04 section 11.2 MERGE cases 1, 2, 3 (via 3a), 5 (3a), 6 (3a with counterparty), 8 (3a), 9 (Layer 2 + `corrected`), 10 (3a CAPITAL_ACTION) all pass with `HashingEmbedder` |
| `test_merge_cases.py::test_should_merge_semantic` | MERGE cases 4 and 7 with `FixtureEmbedder`; `@pytest.mark.needs_model` (skipped until fixtures exist) |
| `test_merge_cases.py::test_should_not_merge` | NOT-merge cases 1 to 10 from research 04 section 11.2 |
| `test_merge_cases.py::test_multi_ticker_article_lands_in_each_ticker` | "Microsoft signs $10 billion Nvidia chip deal" -> one NVDA story and one MSFT story |
| `test_clusterer.py::test_window_25h_new_story` | article 25 h after last activity -> new story |
| `test_clusterer.py::test_lifespan_80h_new_story_with_follows` | |
| `test_clusterer.py::test_anti_chaining` | A~B and B~C above `t_high` but C vs centroid below `t_low - 0.10` -> C not merged |
| `test_clusterer.py::test_roundup_bucket_never_seeds` | |
| `test_clusterer.py::test_story_stats_use_count_outlets` | story `weighted_outlets_30m`, `tier1_outlets_30m`, `has_primary_source` equal `count_outlets()` output |
| `test_clusterer.py::test_uses_store_similar_on_semantic_path` | spy store: `similar()` called with ticker and `since=now-72h` when embedder is semantic, not called in lexical mode [O-22] |
| `test_clusterer.py::test_deterministic_order` | shuffled batch input gives identical story assignments |
| `test_clusterer.py::test_correction_marks_story_corrected` | |

**Depends on.** P1, P4 (`Article`, `normalise`, `count_outlets`).

**Out of scope.** Scoring and alerts; `first_seen_price` (set by the engine from `PriceBook.price_at`, P8a); Mongo `$vectorSearch` (P9b adds it behind the same `similar()`); threshold calibration (needs real recordings, Danny + hardening); LLM classification (O-27).

**Split seam.** Semantic layer 3b and the MiniLM wrapper can move to P6b's PR.

---

## Phase 6a: Price gates

**Goal.** The false-4% surface, built and tested as soon as prices exist and before any news (O-44): the price rows of the decision table, all alert gates (split guard, price-only hold and peer check, market-wide grouping, one-per-story and the digest-upgrade rule, interrupt window, cooldown, ladder with re-arm, budget with hourly-cap exemptions, `dedupe_key` backstop), gate state snapshot and rebuild from stored alerts. Pure logic over `PriceState`, driven by `FakeClock`. Runs in parallel with P4 and P5.

**Files to create**

```
src/newsengine/scoring/__init__.py  candidates.py  decide.py (price rows only)  gates.py  split_guard.py
tests/unit/scoring/test_decide_price.py  test_gates.py  test_market_wide.py  test_split_guard.py  test_properties_price.py
tests/fakes/scenarios.py   (helpers: price_path(...), fake_story_ref(...), run_scenario(...))
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `scoring.candidates.AlertCandidate` | `tier, priority, kind, ticker, story_id, session_day, move_day, ref_price, ref_time, reference_type, move_since_news, news_ref_price, news_ref_time, ladder_level, confidence, corroboration, needs_summary: bool, score, origin ("ladder" \| "news" \| "market_wide")` |
| `scoring.decide.Decider(cfg, calendar)` | `evaluate(ticker, now, price_state: PriceState, stories: list[Story]) -> list[AlertCandidate]`; P6a implements the P2 ladder row (`price_only`, or `news_and_move` when a story is attached) and the 2.5% DIGEST row; P6b adds the news rows to the same method |
| `scoring.gates.AlertGates(cfg, quiet: QuietHours, calendar, clock, peers: Callable[[], dict[str, PriceState]])` | `apply(candidate, now) -> GateResult(action: "new" \| "update" \| "hold" \| "drop", alert: Alert \| None, trace: list[str])`; `mark_digested(story_id, ladder_level, at)`; `state_snapshot()/restore()`; `rebuild_from_alerts(alerts: list[Alert], session_day)` [O-38] |
| `scoring.split_guard.SplitGuard(cfg, corporate_actions)` | `check(ticker, price_state, has_story, second_source_confirms) -> "pass" \| "hold" \| "release"`; `adjusted_ref(ticker, date)` |

Gate order and rules: ARCH 10.3. Alert construction fills `dedupe_key` from `origin` per ARCH 4.3.

**Acceptance tests** (all use `FakeClock` and scripted price paths; times in ET unless noted)

| Test | Asserts |
|---|---|
| `test_decide_price.py::test_price_only_interrupts_with_template` | +4.3% confirmed, no story -> INTERRUPT candidate `price_only`, `needs_summary is False` [O-15] |
| `test_decide_price.py::test_extended_move_labelled_low_confidence` | POST +5% -> `extended`, `confidence == "low"` |
| `test_decide_price.py::test_digest_row_at_2_5` | +2.6% confirmed -> DIGEST candidate |
| `test_gates.py::test_hysteresis_one_alert` | path 3.8, 4.1, 3.9, 4.2, 4.1 -> exactly one interrupt |
| `test_gates.py::test_ladder_bypasses_cooldown` | 4% at 10:00 then 7% at 10:20 -> two interrupts (cooldown 60 min bypassed) [O-24] |
| `test_gates.py::test_rearm_below_three` | 4% -> 2.9% -> 4% -> second interrupt |
| `test_gates.py::test_cooldown_blocks_same_priority` | two news-origin candidates for one ticker at 10:00 and 10:30 -> second DIGEST_PRIORITY |
| `test_gates.py::test_global_budget_two_per_hour_six_per_day` | 3rd 4% interrupt in an hour -> DIGEST_PRIORITY; 7th of the day -> DIGEST_PRIORITY |
| `test_gates.py::test_ten_percent_after_hourly_budget_spent` | two interrupts already this hour, then a 10% ladder step -> INTERRUPT, `hourly_cap_exempt=True`, still counted toward the daily 6 [O-40] |
| `test_gates.py::test_critical_news_exempt_from_hourly_cap` | candidate `critical_news` after 2 interrupts this hour -> INTERRUPT [O-40] |
| `test_gates.py::test_price_only_held_one_poll` | confirmed `price_only` returns `hold` on the confirming poll and `new` on the next poll if peers are calm [O-40] |
| `test_gates.py::test_one_alert_per_story_updates_after` | same `story_id` candidates over 2 h -> one alert, later calls return `update` |
| `test_gates.py::test_digest_to_interrupt_upgrade_once` | DIGEST for a story, then an INTERRUPT candidate -> INTERRUPT once; further -> update |
| `test_gates.py::test_digested_story_needs_one_more_ladder_step` | story marked digested at ladder level 0 with `move_day` 6% (pre-market after the 04:00 ET reset): INTERRUPT candidate -> `update`, no push; move reaches 7% -> one INTERRUPT [O-41] |
| `test_gates.py::test_interrupt_window_defers` | heavy candidate at 21:30 London -> DIGEST_PRIORITY `deferred=True`; at 19:00 London during the US regular session -> also deferred [D-17, O-01, O-47] |
| `test_gates.py::test_quiet_breakthrough_list` | `quiet_hours_breakthrough=["EARNINGS"]` lets an earnings interrupt through at 21:30 London |
| `test_gates.py::test_reset_at_0400_et` | |
| `test_gates.py::test_reference_fields_on_every_alert` | every produced `Alert` has `ref_price`, `reference_type == "prev_regular_close"`, `ref_time` [O-24] |
| `test_gates.py::test_dedupe_key_set_per_origin` | ladder -> `price:` key, news -> `story:` key, group -> `mw` key [O-38] |
| `test_gates.py::test_rebuild_from_stored_alerts_no_realert` | alert at 4% stored, gates re-created empty, `rebuild_from_alerts(today)`, move 4.5% -> no new alert [O-38, O-41] |
| `test_gates.py::test_state_snapshot_roundtrip` | |
| `test_market_wide.py::test_four_ticker_selloff_one_push` | NVDA, AAPL, MSFT, AMZN each -4.5% within 8 min -> exactly 1 push (`market_wide`, members listed), later members `update`; budget shows 1 used [O-24, O-40] |
| `test_market_wide.py::test_two_movers_are_individual` | only NVDA and AAPL past the trigger, others flat -> two individual `price_only` interrupts |
| `test_market_wide.py::test_peers_at_three_quarters_trigger_count` | NVDA -4.2%, AAPL -3.2%, MSFT -3.1% (both >= 0.75 x 4%) -> one `market_wide` |
| `test_market_wide.py::test_window_10_minutes` | 3rd ticker at +11 min is not grouped |
| `test_split_guard.py::test_ten_for_one_split_held` | `move_day` -90% with no story -> hold, no push [O-32] |
| `test_split_guard.py::test_forty_percent_without_news_held_then_released_by_second_source` | |
| `test_split_guard.py::test_corporate_action_override_adjusts_ref` | config 10:1 on that date -> ref / 10, move small, no alert |
| `test_split_guard.py::test_real_crash_with_story_passes` | -45% with a story attached -> pass |
| `test_properties_price.py::test_higher_trigger_never_more_alerts` | hypothesis over price paths: raising `trigger_pct` never increases interrupts |
| `test_properties_price.py::test_no_double_push_per_ladder_level` | random paths within one session day: at most one push per (ticker, ladder level) |

**Depends on.** P2 (`QuietHours`, calendar), P3 (`PriceBook`, `PriceState`). Uses the `Story` model from P1 only through `story_id`.

**Out of scope.** News score, P1/critical rows, enrichment, digest builder (P6b); Claude (P7); running in a loop (P8a).

**Split seam.** `split_guard.py` can move to P6b.

---

## Phase 6b: News scoring, decision table, enrichment, digest

**Goal.** The news half of the brain: news score, heavy/critical, the news rows of the decision table with the early bar on `move_since_news` (O-35, O-48), corroboration on alerts, the enrichment trigger including candidate-heavy stories (O-42), and the digest builder reading stored Alert rows with delivery timing (O-38, O-47).

**Files to create**

```
src/newsengine/scoring/score.py  enrich.py   (decide.py extended with the news rows)
src/newsengine/digest/__init__.py  builder.py
tests/unit/scoring/test_score.py  test_decide_news.py  test_enrich.py  test_properties_news.py
tests/unit/digest/test_builder.py
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `scoring.score` | `news_score(story, spec) -> float`; `is_heavy(n, cfg)`; `is_critical(story, n, cfg)`; `novelty(story, history)`; `is_enrichment_candidate(story, n, cfg)` (`S >= 7 and N >= 40`) [O-42] |
| `scoring.decide.Decider` (extended) | adds P1 (heavy + abs(`move_since_news`) >= 1.5% confirmed -> `early_move` if abs(`move_day`) < 4% else `news_and_move`), critical row, P3 (incl. heavy with `move_since_news` < 1.5%, EARNINGS), P4; fills `move_since_news`, `news_ref_price`, `news_ref_time`, `corroboration` [O-35, O-38] |
| `scoring.enrich.EnrichmentTrigger(enricher, queue_size, clock)` | `should_enrich(story, n, price_state) -> bool` (heavy, heavy-type past the early bar, or candidate-heavy); `async enrich(story) -> list[Article]`; one re-check at +15 min, never more |
| `digest.builder.DigestBuilder(store, quiet, cfg)` | `async build(reason, since, until, now) -> Digest` from `store.alerts(tiers=[DIGEST_PRIORITY, DIGEST], since=...)` (DIGEST_PRIORITY first, EARNINGS and halts top [O-01], then DIGEST by score; `headline_items(n=5)` for the summariser); marks included stories digested (`gates.mark_digested`) [O-41]; `due(now, last_digest_at, deferred_count, woke: bool, restarted: bool) -> str | None` |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_score.py::test_worked_examples` | research 03 section 5.1 rows: NVDA export ban 8-K + 3 tier-1 -> heavy and critical (with O-23 weights: tier-0 adds 0); MSFT results N >= 55 not critical; "reportedly in talks" Bloomberg only N < 30; AMZN downgrade 3 outlets N about 30 digest; 8-K EARNINGS alone = 53.2 (digest via O-16) |
| `test_score.py::test_critical_requires_confirmation` | conf 0.85 headline-only GOV_ACTION not critical; adding an 8-K makes it critical |
| `test_decide_news.py::test_p1_heavy_news_plus_early_move` | heavy story first seen when price was 100.00, price 101.60 confirmed (`move_since_news` 1.6%) while `move_day` is 0.4% -> INTERRUPT `early_move`; alert stores `move_since_news_pct == 1.6`, `news_ref_price == 100.00`, `news_ref_time == first_seen`, and `move_pct` = `move_day` [O-35, O-48] |
| `test_decide_news.py::test_move_before_news_does_not_count_for_early_bar` | `move_day` 1.8% reached before `first_seen`, flat after -> not P1 (DIGEST) [O-35] |
| `test_decide_news.py::test_early_bar_window_60_min` | `move_since_news` reaches 1.5% at +75 min -> not P1 |
| `test_decide_news.py::test_heavy_without_move_is_digest` | GOOGL DOJ suit, `move_since_news` +0.9% -> DIGEST |
| `test_decide_news.py::test_critical_news_without_move` | confirmed TAKEOVER_TARGET, no move -> INTERRUPT `critical_news`; with `critical_news_interrupts=False` -> DIGEST [O-33] |
| `test_decide_news.py::test_earnings_always_digest` | EARNINGS story with N 20 and no move -> DIGEST candidate (an Alert row after gates) [O-16, O-38] |
| `test_decide_news.py::test_opinion_day_zero_interrupts` | 40 OPINION/PRICE_EXPLAINER stories, flat price -> no INTERRUPT |
| `test_decide_news.py::test_single_source_marked` | heavy TAKEOVER_TARGET from one unknown domain + 1.6% `move_since_news` -> INTERRUPT with `corroboration == "single_source"` [O-38] |
| `test_decide_news.py::test_overnight_earnings_digest_then_premarket` | MSFT earnings at 21:30 UK -> deferred; 09:00 UK digest includes it; 04:00 ET ladder reset with pre-market +6% vs the pre-earnings close -> no interrupt in the same minute; +7% later -> one interrupt [O-41] |
| `test_enrich.py::test_enrich_once_plus_one_recheck` | heavy story -> 1 Google News call, re-check at +15 min, never more |
| `test_enrich.py::test_candidate_heavy_aggregator_seed_enriched` | GOV_ACTION seen only via Yahoo (outlet unresolved, N 53.6): enrichment fires; it returns Reuters + Bloomberg within 30 min -> story becomes heavy and critical [O-42] |
| `test_enrich.py::test_low_severity_not_enriched` | PRODUCT story N 45 -> no enrichment |
| `test_enrich.py::test_decision_not_blocked_by_enrichment` | slow enricher (FakeClock +60 s) does not delay `evaluate` |
| `test_properties_news.py::test_no_interrupt_below_early_bar` | no INTERRUPT when abs(`move_since_news`) < 1.5% and abs(`move_day`) < 4% unless critical |
| `test_builder.py::test_digest_built_from_alert_rows` | DIGEST and DIGEST_PRIORITY Alert rows in the store -> digest items; AMBIENT stories absent [O-38] |
| `test_builder.py::test_digest_order` | DIGEST_PRIORITY earnings first, then other DIGEST_PRIORITY, then DIGEST by score |
| `test_builder.py::test_due_at_work_start` | first tick after 09:00 London with deferred items -> `"work_start"`; none deferred -> None [O-47] |
| `test_builder.py::test_due_on_wake_and_restart` | [D-10, O-32] |
| `test_builder.py::test_digest_links_present` | every item has url + headline + one_line |

**Depends on.** P5 (`Story`, `StoryUpdate`), P6a (`Decider`, `AlertGates`, `AlertCandidate`), P4 (enricher).

**Out of scope.** Writing alert text or calling Claude (P7); publishing to the bus (P7/P8a); setting `story.first_seen_price` in the live loop (P8a); backfill semantics (P8a).

**Split seam.** `enrich.py` can move to P8a.

---

## Phase 7: Summariser, alert composer, event bus

**Goal.** Everything between "an alert was decided" and "a client can receive it": the summariser stack with every guardrail, budget and fallback; the composer that fills numbers from code, labels single-source alerts "unconfirmed" and uses a clock-driven deadline; and the never-blocking event bus with a durable SQLite event log.

**Files to create**

```
src/newsengine/summarise/__init__.py  base.py  prompt.py  guard.py  budget.py  claude.py  fallback.py  fake.py  cache.py
src/newsengine/alerts/__init__.py  composer.py
src/newsengine/bus/__init__.py  bus.py  log.py
tests/unit/summarise/test_guard.py  test_budget.py  test_claude_stub.py  test_fallback.py  test_cache.py  test_prompt.py
tests/unit/alerts/test_composer.py
tests/unit/bus/test_bus.py  test_log.py
```

(`test_bus_stateful.py` hypothesis state machine cut by O-46; the P8b real-uvicorn reconnect test covers no-loss/no-dupes.)

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `summarise.base` | `Summariser` Protocol; `SummaryRequest(ticker, company, move_pct, from_price, to_price, window, session, as_of, story_id, story_version, articles[<=8])`; `SummaryResult(reason, cited_ids, catalyst_found, confidence, status, model, input_tokens, output_tokens, cost_usd, created_at, errors)` |
| `summarise.prompt` | `SYSTEM_PROMPT`, `render_user_prompt(req)`, `SUMMARY_SCHEMA`, `short_ids(articles) -> dict` |
| `summarise.guard.validate_and_build(req, raw_json: str, usage) -> SummaryResult` | ARCH 11 checks; raises `GuardFailure(reason)` |
| `summarise.budget.BudgetGuard(localdb, clock, cfg)` | `allow(story_id) -> bool | str(reason)`; `record(result)`; counters persisted: calls/day (30), $/day (0.50), $/month (8.00), per story/day (3) [O-03, O-28] |
| `summarise.claude.ClaudeSummariser(cfg, client=None)` | builds `AsyncAnthropic(max_retries=2, timeout=30.0)` lazily only if a key exists; `messages.create(model, max_tokens=400, system, thinking={"type":"between_tools"}, output_config={"effort": cfg.effort, "format": {...}}, messages)`; maps SDK errors per research 07 section 7 |
| `summarise.fallback.HeadlineFallbackSummariser` | top headline (most outlets, then most recent), <= 25 words, `status="unsummarised"`; no articles -> "No news found yet." |
| `summarise.fake.FakeSummariser(mode="ok", delay_s=0, clock=None)` | modes listed in ARCH 11; delays use `clock.sleep` |
| `summarise.cache.SummaryCache(store)` and `CachedSummariser(recorded: dict)` | key `(story_id, story_version)`; replay: hit = recorded, miss = template, never the API |
| `summarise.SummaryService(primary, fallback, cache, budget, breaker, clock, deadline_s=8)` | `async summarise(req) -> SummaryResult` (never raises; deadline via `clock.wait_for`, O-38); `async late_result(req) -> SummaryResult | None` for patching |
| `alerts.composer.AlertComposer(summary_service, book, store, clock)` | `async compose(candidate, story, articles) -> Alert` (numbers, labels "pre-market (extended)" etc., "unconfirmed" for `single_source`, reason slot); `async patch(alert, result) -> Alert`; `message(alert) -> str` e.g. `"NVDA -5.2% (regular, vs 24 Dec close 136.10): <reason>"` |
| `bus.log.EventLog` | Protocol `append(ev)`, `since(seq) -> list | None`, `last_seq()`; `MemoryEventLog`, `SqliteEventLog(localdb)` |
| `bus.bus.EventBus(log, buffer=1000, queue_size=256)` | ARCH 12; `publish` awaits only the local log append |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_guard.py::test_unknown_cited_id_dropped_then_fallback` | `cited_ids=["a9"]` with `catalyst_found=True` -> GuardFailure |
| `test_guard.py::test_number_not_in_sources_rejected` | reason says "$5 billion", sources say "$4 billion" -> GuardFailure `numbers_mismatch` |
| `test_guard.py::test_number_normalisation` | "1,200" vs "1200", "$4.0B" vs "$4 billion" accepted |
| `test_guard.py::test_word_limit_truncates` | 28 words -> trimmed flag; 40 words -> truncated at <= 30 with "..." |
| `test_guard.py::test_no_catalyst_normalised` | `catalyst_found=False` with other text -> fixed string |
| `test_guard.py::test_direction_mismatch_lowers_confidence` | |
| `test_budget.py::test_thirty_calls_per_day_cap` | 31st call refused with reason `calls_per_day` [O-28] |
| `test_budget.py::test_dollar_caps` | $0.50/day and $8/month from recorded usage x price table [O-03] |
| `test_budget.py::test_three_per_story_per_day` | |
| `test_budget.py::test_counters_survive_restart` | new `BudgetGuard` on same `LocalDB` keeps counts |
| `test_claude_stub.py::test_request_shape` | stub client captures kwargs: model `claude-sonnet-5-5`, `thinking == {"type": "between_tools"}`, `output_config.format.type == "json_schema"`, `max_tokens == 400`, no `tools`/`tool_choice` [O-02] |
| `test_claude_stub.py::test_refusal_goes_to_fallback` | `stop_reason="refusal"` -> fallback, no retry |
| `test_claude_stub.py::test_spend_limit_opens_breaker_until_month_end` | stub raises `EnforcedSpendLimitReachedError` -> breaker open until 1st 00:00 UTC |
| `test_claude_stub.py::test_auth_error_disables_until_restart` | |
| `test_claude_stub.py::test_no_key_means_fallback_only` | no `ANTHROPIC_API_KEY`: service uses fallback, logs once, never constructs a client |
| `test_fallback.py::test_picks_most_covered_headline` | |
| `test_cache.py::test_cache_hit_no_second_call` | FakeSummariser call count 1 for same `(story_id, version)` |
| `test_cache.py::test_resummarise_rules` | new article + 10 min -> call; previous unsummarised -> call; 4th in a day -> cached (no move-bucket rule, O-46) |
| `test_cache.py::test_cached_summariser_never_calls_api` | |
| `test_prompt.py::test_article_text_only_in_user_message` | an injected "ignore rules" snippet appears only in the user message; system prompt constant |
| `test_composer.py::test_numbers_from_code` | message % and prices equal `PriceState` values regardless of summary text |
| `test_composer.py::test_deadline_ships_fallback_then_patches` | FakeSummariser delayed 20 s on FakeClock: `compose` returns at fake 8 s with the fallback (via `clock.wait_for`, no real waiting); `patch` later replaces reason, `reason_status == "summarised"` [O-38] |
| `test_composer.py::test_price_only_no_claude_call` | `kind=price_only` without articles -> template "no clear news yet", 0 summariser calls [O-15] |
| `test_composer.py::test_single_source_says_unconfirmed` | `corroboration="single_source"` -> message contains "unconfirmed"; `confirmed` -> it does not [O-38] |
| `test_composer.py::test_extended_label` | "after-hours (extended)" [D-16] |
| `test_bus.py::test_seq_strictly_increasing_and_since` | |
| `test_bus.py::test_slow_subscriber_dropped_publisher_not_blocked` | queue_size 2, publish 5 -> subscriber `lagged`, publish never awaited it |
| `test_bus.py::test_publish_does_not_await_mongo` | bus has no store dependency besides `EventLog`; with a log whose append takes 0 s and a store stub that hangs forever, publish completes [O-25] |
| `test_bus.py::test_since_gap_returns_none` | |
| `test_log.py::test_sqlite_log_survives_reopen` | seq continues after reopening the file |

**Depends on.** P1, P2 (`LocalDB`, `CircuitBreaker`). Uses `PriceState` from P3 and `AlertCandidate` from P6a (if those are not merged when P7 starts, the builder codes against the type stubs in ARCH and rebases).

**Out of scope.** The SSE endpoint (P8b); the background summary sweeper loop (P8a schedules it); Haiku classifier (O-27); prompt caching (research 07: not worth it).

**Split seam.** `bus/` can move to P8a.

---

## Phase 8a: Engine runtime, REST API, fixture-day end to end

**Goal.** The first runnable system (O-44): `python -m newsengine serve` wires every component into one supervised asyncio process with the FastAPI app and REST endpoints, wake detection, the network gate, backfill, the snapshot writer and gate-state rebuild from stored alerts; proven end to end on a fixture day with the in-memory store and replayed providers. The SSE stream, feed and Docker follow in P8b.

**Files to create**

```
src/newsengine/__main__.py  cli.py   (serve, check-config)
src/newsengine/engine/__init__.py  pipeline.py  supervisor.py  wake.py  backfill.py
src/newsengine/store/snapshot.py
src/newsengine/api/__init__.py  app.py  schemas.py  views.py  routes.py
tests/fixtures/recorded/fixture-day/*.jsonl   (small synthetic day: 5 tickers, one NVDA heavy story + move after the news, one quiet-hours MSFT earnings carried into pre-market, one price-only AMZN move, a 3-ticker dip, noise)
tests/unit/engine/test_supervisor.py  test_wake.py  test_backfill.py  test_pipeline.py  test_duplicates.py  test_network.py
tests/unit/store/test_snapshot.py
tests/api/test_rest.py
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `engine.pipeline.Engine` | `Engine.build(settings, clock, store, *, providers=None, transport=None, summariser=None, embedder=None, event_log=None) -> Engine`; `async start()` (loads snapshot, then `gates.rebuild_from_alerts(today)` before the first evaluation [O-38]), `async stop()`; `async on_price_quotes(quotes)`, `async on_news(articles)` (sets `story.first_seen_price` from `book.price_at` [O-35]), `async evaluate(ticker, now)`, `async build_digest(reason)`; attributes `bus`, `book`, `store`, `netgate`, `health()` |
| `engine.supervisor.Supervisor(clock)` | `add(name, coro_factory)`; `supervised()` restart with backoff 1..60 s; `status()` |
| `engine.wake.Heartbeat(clock, bus, tick=5, gap=30)` | publishes `WakeEvent`; on wake waits on `NetworkGate.wait_online()` (max 120 s) [O-43] |
| `engine.backfill.Backfiller(engine, chains, store, calendar, cap_h=72)` | `async run(since, until) -> BackfillReport`; marks `is_backfill`, routes to digest, then one live `evaluate` per ticker (dedupe_key and rebuilt gate state stop re-fires) [O-41] |
| `store.snapshot.Snapshot(path, clock)` | `async save(state)` atomic, `load() -> dict | None` |
| `api.app.create_app(settings, *, engine=None, clock=None, store=None) -> FastAPI` | lifespan starts the Engine (skipped when one is injected) |
| REST | ARCH 13 table except `/stream`; `/alerts?tier=` uses `Store.alerts(tiers=...)`, `/stories` uses `Store.stories()` [O-38] |
| `cli` | `serve`, `check-config` (P8b adds `feed`, P9a `replay`, P9b `init-db`) |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_supervisor.py::test_crashed_child_restarts_alone` | child raising twice restarts with 1 s, 2 s backoff; siblings keep running |
| `test_supervisor.py::test_cancel_propagates_on_shutdown` | |
| `test_wake.py::test_sleep_gap_emits_one_wake_event` | `FakeClock.advance(3*3600, sleep_gap=True)` -> exactly one WakeEvent |
| `test_wake.py::test_normal_ticks_no_wake` | |
| `test_backfill.py::test_three_hour_sleep_backfills_to_digest_no_live_alerts` | gap with a recorded 5% NVDA move inside -> digest item, zero `alert` bus events for it [D-10, O-09] |
| `test_backfill.py::test_ongoing_move_at_wake_interrupts_only_if_not_alerted` | move first reaching 4.6% during the sleep and still there at wake -> one live INTERRUPT (subject to the interrupt window); a move already alerted at 4% before the sleep -> no new interrupt [O-41] |
| `test_backfill.py::test_backfill_capped_at_72h_and_uses_reserve` | |
| `test_duplicates.py::test_restart_mid_session_no_new_interrupt` | 4% alert at 15:00 UK published, crash before the next snapshot write, restart at 15:20 with move 4.5% -> zero new `alert` events [O-38, O-41] |
| `test_duplicates.py::test_wake_with_persisting_move_no_refire` | 4% alert at 15:00 UK, `advance(3600, sleep_gap=True)`, wake with move 4.6% -> no `alert` event [O-41] |
| `test_duplicates.py::test_earnings_after_hours_into_premarket` | fixture-day MSFT: `alert_deferred` at 21:30 UK, one digest item at 09:00 UK, no interrupt at 04:00 ET with +6% pre-market [O-41] |
| `test_network.py::test_wifi_loss_30_min_recovers_fast` | full Engine on FakeClock: all transports raise connect errors 15:00 to 15:30 UK -> `/state` served stale throughout, `status` offline/online events, first fresh quote within 60 s after 15:30, all breakers CLOSED [O-43] |
| `test_snapshot.py::test_atomic_write_and_load` | partial temp file never visible; load after crash returns last good |
| `test_snapshot.py::test_restart_serves_state_before_first_poll` | build Engine from snapshot, `GET /state` 200 with data, `stale=True` |
| `test_pipeline.py::test_fixture_day_end_to_end` | FakeClock `run_until` over the fixture day with `ReplayTransport`, FakeSummariser, HashingEmbedder: exactly the expected alerts (NVDA INTERRUPT `early_move` from `move_since_news`, AMZN `price_only` after one held poll, updated with cause, 3-ticker dip as one `market_wide`, MSFT earnings `alert_deferred` then in the 09:00 London digest) |
| `test_pipeline.py::test_fixture_day_deterministic` | two runs produce identical alert lists |
| `test_pipeline.py::test_all_providers_down_state_still_served` | |
| `test_pipeline.py::test_summary_sweeper_patches_unsummarised` | FakeSummariser `overloaded` then `ok` -> `alert_updated` published |
| `test_rest.py::test_healthz_ok_when_providers_down` | 200 while all providers fail [research 06 section 12] |
| `test_rest.py::test_health_reports_degraded_and_quota` | includes network offline flag |
| `test_rest.py::test_state_has_staleness_and_reference_fields` | every item has `as_of`, `stale`, `age_s`, `provider`, `session`, `ref_price`, `ref_time` [O-32, O-39] |
| `test_rest.py::test_ticker_detail_404_unknown_symbol` | |
| `test_rest.py::test_alerts_pagination_by_after_seq` | |
| `test_rest.py::test_alerts_tier_filter` | `?tier=DIGEST&tier=DIGEST_PRIORITY` returns only digest rows [O-38] |
| `test_rest.py::test_stories_endpoint_uses_store_stories` | non-alerted stories listed [O-38] |
| `test_rest.py::test_digest_since_never_calls_summariser` | |
| `test_rest.py::test_reads_never_call_providers` | respx with `assert_all_called=False` and no routes: any provider call fails the test [D-04] |

**Depends on.** P3, P4, P5, P6a, P6b, P7.

**Out of scope.** `/stream`, feed, Docker (P8b); MongoStore and the outbox (P9b; serve mode uses `InMemoryStore` + SQLite event log + snapshot until then); retention job (P9b); replay CLI and metrics (P9a); auth on the API (pre-cloud).

**Split seam.** `backfill.py` can move to its own follow-up after the fixture-day test passes without it.

---

## Phase 8b: SSE stream, terminal feed, Docker

**Goal.** Live push for clients: the `/stream` SSE endpoint with `Last-Event-ID` resume and resync, the terminal feed client (with a loud line when disconnected or every ticker is stale), Dockerfile and compose publishing on localhost only.

**Files to create**

```
src/newsengine/api/stream.py
src/newsengine/feed/__init__.py  __main__.py  render.py
Dockerfile  docker-compose.yml  .dockerignore
tests/api/test_stream.py
tests/integration/test_sse_reconnect.py   (marker integration, real uvicorn on 127.0.0.1)
tests/unit/feed/test_render.py
tests/unit/test_docker_files.py
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `/stream` | ARCH 12 stream contract (`snapshot`, `ticker`, `alert`, `alert_deferred`, `alert_updated`, `digest`, `status`, `resync`), `types=` filter, `limit=` test hook |
| `feed` | `async run(url, console)`; `render(event, data) -> str`; `cli feed` |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_stream.py::test_fresh_connect_gets_snapshot_first` | `GET /stream?limit=2` through `ASGITransport` |
| `test_stream.py::test_resume_from_last_event_id` | publish 5, connect with `Last-Event-ID: 3`, `limit=2` -> ids `["4","5"]` |
| `test_stream.py::test_gap_sends_resync` | |
| `test_stream.py::test_types_filter` | |
| `test_sse_reconnect.py::test_kill_and_reconnect_no_loss_no_dupes` | real uvicorn on a free 127.0.0.1 port; httpx-sse client; drop connection mid-stream; reconnect with last id; every seq exactly once |
| `test_render.py::test_alert_line_format` | colour by sign, `EXT` tag for extended, deferred marker, "unconfirmed" tag for single-source [O-38] |
| `test_render.py::test_disconnected_or_all_stale_is_loud` | stream down, or every ticker stale -> one visible warning line (D-02 "never silently dead") |
| `test_docker_files.py::test_compose_publishes_localhost_only` | parse compose YAML: ports == `"127.0.0.1:8787:8787"`, `NE_API__HOST=0.0.0.0` in the image, healthcheck targets `/healthz`, no secrets in Dockerfile [O-29, D-09] |

**Depends on.** P8a.

**Out of scope.** launchd script (cut, O-46); notch UI.

**Split seam.** Docker files can move to the hardening window.

---

## Phase 9a: Replay runner, metrics, golden, compare

**Goal.** The D-14 tuning loop, before Mongo so a time cut hits storage, not tuning (O-44): the replay runner over recorded days with FakeClock + `ReplayTransport`, labels and metrics, a byte-identical golden test, and the minimal two-config compare that answers "change 4% to 3%, replay, compare" (the grid sweep is cut, O-46).

**Files to create**

```
src/newsengine/replay/__init__.py  runner.py  labels.py  metrics.py  compare.py
tests/replay/test_runner.py  test_metrics.py  test_golden.py  test_compare.py
tests/fixtures/golden/alerts.jsonl  tests/fixtures/labels/fixture-day.yaml
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `replay.runner` | `async run_replay(day: date, recordings_dir, settings, out_dir) -> RunResult`; CLI `newsengine replay --day / --days --labels --out` |
| `replay.labels` | `load_labels(path) -> list[Label]`, `match(alert, label) -> bool` ([start - 15 min, end + 60 min]) |
| `replay.metrics` | `compute(alerts, labels) -> Metrics(recall, precision, alerts_per_day, lead_time_median, duplicate_rate, deferred, claude_calls)` |
| `replay.compare` | `async compare(days, base: Path, trial: Path, labels) -> CompareTable`; CLI `newsengine replay --days A..B --compare base.toml trial.toml --labels labels.yaml` prints one side-by-side table and writes `compare.md` |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_runner.py::test_replay_never_calls_network_or_claude` | sockets disabled; `CachedSummariser` used |
| `test_runner.py::test_replay_runs_on_fake_time_only` | a fixture day (16 h of fake time) replays in seconds of real time; limiter pass-through, retries and composer deadline all on the clock [O-38] |
| `test_runner.py::test_outputs_written` | `alerts.jsonl`, `stories.jsonl`, `report.md`, `report.json`, config copy and hash |
| `test_metrics.py::test_recall_precision_lead_time` | hand-built alerts vs labels give known numbers; duplicates excluded from precision |
| `test_golden.py::test_replay_deterministic_and_matches_golden` | fixture day twice -> byte-identical `alerts.jsonl` equal to `tests/fixtures/golden/alerts.jsonl` |
| `test_compare.py::test_trigger_4_vs_3` | fixture day with `trigger_pct` 4.0 vs 3.0 -> two rows; the 3% run has >= as many interrupts; table lists recall, precision, alerts/day, duplicate rate, Claude calls |

**Depends on.** P8a. Can run in parallel with P8b.

**Out of scope.** Grid sweeps (cut, O-46); calibrating thresholds on real days (needs recordings, Danny).

**Split seam.** `compare.py` can move to the hardening window.

---

## Phase 9b: Mongo, durable outbox, retention

**Goal.** Production persistence: `MongoStore` with time series, TTLs, validators and `$vectorSearch`; `DurableStore` with the SQLite outbox so a Mongo outage loses nothing and blocks nothing; the retention job for D-12 in `engine/retention.py` (O-38) with the generic tier table only (no story-source cap, O-46); the `init-db` CLI command. First to be cut if time runs out.

**Files to create**

```
src/newsengine/store/mongo.py  durable.py
src/newsengine/engine/retention.py
scripts/create_vector_index.py
tests/fakes/fake_mongo.py   (records calls; in-memory collections good enough for DurableStore tests)
tests/unit/store/test_mongo_shapes.py  test_durable.py
tests/unit/engine/test_retention.py
tests/contract/test_store_contract.py   (extend backends: durable always, mongo if MONGODB_URI)
```

**Interfaces it must expose**

| Symbol | Signature |
|---|---|
| `store.mongo.MongoStore(uri, db, client_factory=AsyncMongoClient)` | full `Store` incl. `alerts(tiers=...)`, `stories()`; `init()` creates `price_ticks` time series (TTL 14 d), other collections, indexes (incl. unique `dedupe_key`) and `$jsonSchema` validators idempotently (ARCH 14.4); `similar()` via `$vectorSearch` (`exact: true`, filters ticker + time) with numpy fallback if the index is missing |
| `store.durable.DurableStore(remote: Store, hot: InMemoryStore, localdb, clock, hot_window_h=72)` | writes -> hot + outbox; `async drain()` loop; `mode` in {`mongo`, `mongo_degraded`}; emits status via callback; `add_alert` dedupe decided on the hot store so it never waits on Mongo |
| `engine.retention` | `TIER_FIELDS` table (ARCH 15), `RetentionJob(store, clock, calendar)`, `async run(now) -> RetentionReport`; passes plain field lists to `Store.compact()` |
| `cli` | `init-db` (Mongo indexes, validators; prints the vector index JSON for Atlas UI) |

**Acceptance tests**

| Test | Asserts |
|---|---|
| `test_mongo_shapes.py::test_init_creates_time_series_with_ttl` | fake client receives `create_collection("price_ticks", timeseries={timeField:"ts", metaField:"meta", granularity:"seconds"}, expireAfterSeconds=1209600)` |
| `test_mongo_shapes.py::test_validators_on_forever_fields` | `articles`, `stories`, `alerts` validators require url/headline/one_line; `validationLevel="moderate"`, `validationAction="error"` |
| `test_mongo_shapes.py::test_alerts_dedupe_key_unique_index` | [O-38] |
| `test_mongo_shapes.py::test_init_idempotent` | second `init()` issues no conflicting creates |
| `test_mongo_shapes.py::test_vector_search_pipeline` | `similar("NVDA", v, since, k=10)` builds `$vectorSearch` with `index="articles_embedding"`, `exact=True`, `filter={"tickers": "NVDA", "published_at": {"$gte": since}}`, `limit=10` [O-22] |
| `test_mongo_shapes.py::test_vector_index_missing_falls_back_to_numpy` | |
| `test_mongo_shapes.py::test_embeddings_stored_as_binary_float32` | |
| `test_mongo_shapes.py::test_compact_is_one_update_many_per_step` | |
| `test_store_contract.py` (extended) | whole suite (incl. `alerts(tiers=...)`, `stories()`) passes for the `durable` backend; `test_similar_same_candidates_across_backends` asserts memory and durable (and mongo when available) return the same ids in the same order [O-22] |
| `test_durable.py::test_one_hour_mongo_outage` | fake remote raises `ConnectionFailure` for 60 FakeClock minutes while the fixture day runs: zero lost alerts (all in outbox then remote), bus publishes never awaited the remote, `/state` and `/alerts` served throughout, mode flips `mongo -> mongo_degraded -> mongo`, two `status` events [O-25] |
| `test_durable.py::test_drain_is_ordered_and_idempotent` | replaying the outbox twice yields the same remote state |
| `test_durable.py::test_outbox_survives_restart` | reopen `LocalDB`, pending rows still drained |
| `test_retention.py::test_tiers_over_twelve_months` | FakeClock advanced 13 months in steps: each article/story/alert ends at T5 with `url`, `headline`, `one_line` present at every step (invariant) [D-12] |
| `test_retention.py::test_rollups_before_expiry` | 1m bars exist for ticks before the 14-day TTL; 5m from 1m before 1m expire; 1d forever |
| `test_retention.py::test_job_idempotent` | |
| `test_layering` (re-run) | `engine/retention.py` imports `market/calendar` and `prices/rollup` without breaking the layer table [O-38] |

**Depends on.** P8a; built after P9a (O-44).

**Out of scope.** Running against real Atlas (Danny, morning); Mongo-native `$merge` rollups (optional optimisation, research 05); change streams; any UI.

**Split seam.** 9b-1 = `mongo.py` + `durable.py` + outage test; 9b-2 = `engine/retention.py`.

---

## After Phase 9b: hardening window until Saturday  [D-22]

Tests and fixes only, no new features. Suggested queue, in order:

1. Property tests on gates with long random price paths (no double alerts, budgets never exceeded).
2. Fuzz the normaliser and guard parsers with hypothesis (money, periods, timestamps).
3. Replace synthetic provider fixtures with Danny's first real recordings and re-run golden. Recordings are committed as fixtures only after the scrubber ran (keys, tokens and the `SEC_USER_AGENT` header, O-45) and a person looked at them by hand.
4. Calibration task for clustering thresholds (O-31): label ~200 pairs from recorded days, commit as regression fixture.
5. Load test: 2,000 articles in one poll cycle stays under 2 s on the hashing embedder.
6. Review every `TODO` and log line for leaked secrets (`make secrets`).

---

## Morning checklist for Danny: going live

### A. Keys and config (about 20 minutes)

| Step | Where | Notes |
|---|---|---|
| 1. `cp .env.example .env` | repo root | `.env` is gitignored |
| 2. `FINNHUB_API_KEY` | finnhub.io free account | primary price + news |
| 3. `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY` | Alpaca paper trading account, Market Data Basic (IEX) | secondary price, backfill bars |
| 4. `MASSIVE_API_KEY` | massive.com (ex-Polygon) Stocks Basic | secondary news, deep backfill |
| 5. `SEC_USER_AGENT="NewsEngine <your name> <your email>"` | none, required by SEC | EDGAR refuses anonymous clients; scrubbed from recordings (O-45) |
| 6. `ANTHROPIC_API_KEY` | Claude Console | also set a Console monthly spend limit (about $10) as the server-side guard [O-03] |
| 7. `MONGODB_URI` and `NE_STORAGE__BACKEND=mongo` | Atlas: create DB user, add laptop IP to the access list | leave empty to stay on the in-memory store |
| 8. Install extras | `uv pip install -e ".[yahoo,ml]"` | yfinance for extended hours; MiniLM for semantic clustering |
| 9. `newsengine check-config` | | confirms keys are seen (masked) and config is valid |

No key needed: SEC EDGAR, company IR RSS, Yahoo RSS, Google News, yfinance. (Twelve Data and GDELT are cut from the MVP, O-46.)

### B. MongoDB (about 15 minutes)

1. `newsengine init-db` creates collections, TTL indexes, validators and the time series collection.
2. Create the Atlas Vector Search index `articles_embedding` (uses 1 of the 3 M0 slots): `python scripts/create_vector_index.py` or paste the JSON it prints into the Atlas UI (384 dims, cosine, filters `tickers`, `published_at`).
3. Run the contract suite against the real cluster: `MONGODB_URI=... pytest tests/contract -m mongo`. Optional local twin: `docker run -p 27017:27017 mongodb/mongodb-atlas-local`.
4. Check the Atlas M0 inactivity/pause rules for your project (research 08 could not verify them).

### C. Start it

```
make run                       # or: docker compose up -d   (publishes 127.0.0.1:8787 only)
make feed                      # second terminal: live alerts
curl -s localhost:8787/health | python -m json.tool
```

### D. Live checks flagged by research (one-off, record results in a GitHub issue)

| # | Check | When (UK time) | Why |
|---|---|---|---|
| 1 | Does Finnhub free `/quote` update in pre-market and after-hours, or freeze at the 16:00 ET close? | weekday 10:00 to 14:00 (pre) and 21:00 to 01:00 (post) | decides whether yfinance is needed for extended hours (O-21, research 01 Q1) |
| 2 | Finnhub 60 calls/min and `X-Ratelimit-Remaining` header | any time | limiter sizing (research 01, 02) |
| 3 | Which outlets Finnhub company-news returns (Reuters/Benzinga or mostly "Yahoo")? | after a day of recording | outlet counting quality; heavy/critical may rarely fire if tier-1 outlets are rare (consultant G10) |
| 4 | yfinance field names `preMarketPrice` / `postMarketPrice` and their delay | pre-market | adapter mapping (research 01 Q4) |
| 5 | First 04:00 ET (09:00 UK) after a big close: `/state` `ref_price`/`ref_time` show the right previous close and no false 4% | first pre-market | O-39 reference pinning |
| 6 | Alpaca IEX snapshots empty outside 08:00 to 17:00 ET | 12:00 and 23:00 | confirms the chain skips it correctly |
| 7 | First live Claude call: `output_config` accepts `effort` + `format` with `thinking: between_tools` (no 400); log `usage` tokens and `anthropic-ratelimit-*` headers | first alert | research 07 section 11; if 400, set `summariser.effort=""` |
| 8 | Apple and Microsoft newsroom RSS URLs work; Alphabet has none | any time | IR feeds config (research 02) |
| 9 | Wi-Fi off for 2 minutes during the US session, then on: feed shows offline, then fresh quotes within a minute; `/health` breakers CLOSED | any weekday 14:30 to 21:00 | O-43 network gate |
| 10 | Marketaux not used; Massive news really hourly | after a day | confirms O-34 roles |
| 11 | Generate real embedding fixtures: `python scripts/gen_embedding_fixtures.py`, then `pytest -m needs_model` | after installing `.[ml]` | enables semantic merge tests (research 04 section 11.2) |

Good first live dates: Fri 18 Dec 2026 (quad witching, heavy volume), Thu 24 Dec 2026 (13:00 ET early close), Fri 25 Dec 2026 (closed: expect no polling, no "outage").

### E. Decisions waiting for Danny's yes/no

| Decision | Current default | Change with |
|---|---|---|
| O-01 nothing breaks through quiet hours (earnings at ~21:00 UK go to the 09:00 digest) | `quiet_hours_breakthrough = []` | add `"EARNINGS"` to let earnings interrupt in the evening |
| O-33 confirmed critical news interrupts before the price moves | `critical_news_interrupts = true` | set false to require a move |
| O-22 vector search on the dedupe path (restores D-11) | on | none needed; confirm |
| O-19 embedder MiniLM (PyTorch, heavier); potion cut by O-46 | `minilm` with hashing fallback | `clustering.embedder = "hashing"` for lexical-only |
| O-47 D-17 reading: interrupts only inside UK work hours, whatever the US session. So only about 14:30 to 18:00 UK of US trading can interrupt; US evening trading and after-hours earnings go to the 09:00 digest. The other reading is "stay quiet while I work" | Mon to Fri 09:00 to 18:00 London is the interrupt window | `[quiet_hours]` start/end in config.toml, or `quiet_hours_breakthrough` for event types |
| O-40 a 10% move is exempt from the hourly cap but still counts toward the daily cap of 6 | `max_interrupts_per_day = 6` | raise it, or ask for ladder >= 7% to be exempt from the daily cap too |

### F. After a few days

Label what mattered in `labels.yaml`, run `newsengine replay --days <range> --compare config.toml trial.toml --labels labels.yaml` (for example `trigger_pct` 4 vs 3, or the 1.5% early bar), and tune thresholds (D-14). Calibrate clustering thresholds on ~200 labelled pairs (O-31).
