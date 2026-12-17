# 06: Reliability and ingestion architecture

Researcher notes for NewsEngine. Date: 17 Dec 2026. Scope: how the Python engine should be structured so it is always usable (D-02, D-05), survives laptop sleep (D-10), respects quiet hours (D-17) and extended hours (D-16), and is easy to move into Docker later (D-09).

## TL;DR (recommendations)

| Area | Recommendation | Why |
|---|---|---|
| Process model | One Python process, one asyncio loop. FastAPI app + engine supervisor in the same process, each poller a supervised task | 5 tickers and a few providers is tiny. One process = one cache, one health view, nothing to coordinate |
| Scheduling | Plain asyncio loops driven by our own "next due" scheduler. No APScheduler | We need custom sleep/wake and backfill semantics; a scheduler's misfire rules would fight ours |
| Rate limiting | `aiolimiter` 1.3.0, one `AsyncLimiter` per provider, sized at about 80% of the documented free limit, plus a persisted daily quota counter | Small, maintained, asyncio native, has a non-blocking `has_capacity()` so we can fail over instead of waiting |
| Retries | `tenacity` `AsyncRetrying` with `wait_random_exponential`, max 2 to 3 attempts, transient errors only | Jitter avoids synchronised retries; few attempts because failover is the main defence, not retrying |
| Circuit breaker | Write our own (about 60 lines). Do not take a dependency | Python asyncio breaker libraries are stale (aiobreaker last release May 2021, purgatory Jan 2022) |
| Failover | Ordered provider chain per data type from config, with health score (EWMA success, freshness, latency) and hysteresis | D-05: two or more sources per data type, automatic failover |
| Staleness | Every data point carries `source`, `observed_at`, `fetched_at`, `session`; freshness judged against session-aware thresholds; stale data is served with a flag, never hidden | D-02: slightly stale beats blank |
| Sleep/wake | Heartbeat task every 5 s compares wall clock delta to monotonic delta; a gap means the machine slept. On wake: wait for network, backfill from persisted watermarks, build the digest | Works on macOS and inside Docker without native APIs |
| Market calendar | `pandas_market_calendars` (5.7.2, 14 Dec 2026) behind our own `MarketClock` wrapper; extended-hours windows defined in our config; all market logic in `America/New_York` via `zoneinfo` | Handles holidays and early closes; DST mismatch disappears if we never use fixed UK offsets |
| Config | `pydantic-settings`: secrets from `.env`, everything else from `config.toml`, env overrides with prefix `NE_` | D-09: no hardcoded keys, one config file, validated at start |
| Logging | `structlog`, JSON lines to stdout (console renderer in dev), context vars for provider/ticker | Same logs under launchd (file) and Docker (stdout) |
| Health | `/healthz` (liveness) and `/health` (detailed per-provider and per-ticker status) on the FastAPI app | Docker HEALTHCHECK and the future UI both read it |
| Docker | `python:3.12-slim` (multi-arch), native arm64 on the Mac, `buildx --platform linux/amd64,linux/arm64` for the cloud | Same image both places |
| macOS service | User LaunchAgent with `KeepAlive` + `RunAtLoad`, absolute venv python path, logs to files | Restarts on crash and at login |
| Tests | Providers behind `typing.Protocol`; `FakeClock`, scripted fake providers, recorded JSONL fixtures, `respx` for HTTP-level adapter tests | D-14, D-23: build and tune offline |

## 1. Process model: one process, supervised tasks

Recommendation: a single process started with `python -m newsengine`. It builds the FastAPI app (D-15) and runs it with `uvicorn.Server(config).serve()` from our own `asyncio.run(main())`. The FastAPI `lifespan` context starts and stops the engine supervisor (FastAPI docs: https://fastapi.tiangolo.com/advanced/events/).

Why not separate worker processes: with 5 tickers and roughly 4 to 8 providers, the whole workload is a few HTTP calls a minute. Separate workers would need a queue and a shared store just to agree on "last known state", which costs availability rather than adding it.

Task layout inside the loop:

```
main()
 ├─ uvicorn server (FastAPI: /healthz, /health, /state, /events SSE)
 └─ Supervisor
     ├─ heartbeat / wake detector         (every 5 s)
     ├─ price poller   (one per data type, iterates tickers)
     ├─ news poller
     ├─ backfill worker (runs on start and on wake)
     ├─ trigger engine  (consumes normalized events from an asyncio.Queue)
     ├─ notifier / digest builder (respects quiet hours)
     └─ snapshot writer (persists last-known-state every N s)
```

Important detail: `asyncio.TaskGroup` (3.11+) cancels all sibling tasks when one raises. That is the opposite of what we want. Wrap each child in a `supervised()` coroutine that never raises: it catches `Exception`, logs it, sleeps with jittered backoff (1 s, 2 s, 4 s ... capped at 60 s) and restarts the child. Only `CancelledError` (shutdown) propagates. Use the TaskGroup only for clean shutdown.

Use one shared `httpx.AsyncClient` per provider (connection pooling, per-provider timeouts such as `httpx.Timeout(10.0, connect=5.0)`).

## 2. Scheduling: plain asyncio loops, no APScheduler

- APScheduler 3.11.x is the stable line (version history: https://apscheduler.readthedocs.io/en/latest/versionhistory.html). The 4.x line (new async API) has only shown alpha releases in the sources found (for example 4.0.0a6, https://newreleases.io/project/pypi/APScheduler/release/4.0.0a6). I could not open the PyPI page to confirm the current 4.x status (fetch blocked), so treat that as unverified.
- Either way, we need behaviour a general scheduler does not give us: skip polls when the market is closed, poll faster in regular hours than at night, detect sleep and run a backfill instead of replaying missed jobs. A small scheduler is clearer than configuring misfire grace times to approximate it.

Pattern (each poller):

```python
async def run_poller(poller, clock, market):
    while True:
        due = poller.next_due(clock.now(), market.session_at(clock.now()))
        # sleep in short slices so wake-from-sleep is noticed within seconds
        await clock.sleep(min(5.0, max(0.0, (due - clock.now()).total_seconds())))
        if clock.now() >= due:
            await poller.tick()
```

Suggested cadences (configurable, sized against provider quotas from the provider research):

| Session (ET) | Price poll | News poll |
|---|---|---|
| Regular 09:30 to 16:00 | 30 to 60 s | 2 to 5 min |
| Pre 04:00 to 09:30, post 16:00 to 20:00 | 2 to 5 min | 5 min |
| Closed, weekends, holidays | none (last close is valid) | 15 to 30 min (earnings and M&A land overnight) |

Why the short sleep slices: asyncio timers use `time.monotonic()`, and on macOS that clock does not advance while the system is asleep (Python issue 41303, https://bugs.python.org/issue41303, which quotes Apple: the clock "does not increment while the system is asleep"). A single `asyncio.sleep(1800)` started before sleep could fire up to 30 minutes after wake. Sleeping at most 5 s at a time and re-checking wall-clock due times avoids that.

## 3. Per-provider rate limiting

Library: `aiolimiter` 1.3.0 (released 7 Sep 2026, Python 3.10+), a leaky bucket for asyncio (https://pypi.org/project/aiolimiter, docs https://aiolimiter.readthedocs.io/en/stable/).

- `AsyncLimiter(max_rate, time_period)`: at most `max_rate` acquisitions in any `time_period` seconds. Bursts up to `max_rate` pass immediately, then callers wait.
- `has_capacity(amount=1)` is non-blocking. Use it in the failover chain: if the primary has no capacity right now, go to the next provider instead of queuing (availability over latency).
- Create limiters inside the running loop (docs warn against reusing one across event loops; matters for tests that make a new loop per test).
- Per-minute limits go in `AsyncLimiter`. Per-day limits (common on free tiers) need a separate counter persisted to disk so a restart does not reset it. Reset at the provider's documented reset time (often UTC midnight). When the daily budget falls under a reserve (for example 10%), keep the rest for backfill and on-demand checks.
- Size each limiter at roughly 80% of the documented limit, read from config, never hardcoded.
- Treat HTTP 429 as a signal, not just an error: honour `Retry-After`, open that provider's breaker for that long.

## 4. Retries with jittered backoff

Library: `tenacity` (API: https://tenacity.readthedocs.io/en/stable/api.html, repo https://github.com/jd/tenacity).

```python
from tenacity import (AsyncRetrying, retry_if_exception_type, stop_after_attempt,
                      stop_after_delay, wait_random_exponential, before_sleep_log)

retrying = AsyncRetrying(
    retry=retry_if_exception_type((TransientError,)),   # timeouts, connect errors, 5xx
    wait=wait_random_exponential(multiplier=0.5, max=10),
    stop=stop_after_attempt(3) | stop_after_delay(20),
    before_sleep=before_sleep_log(stdlib_logger, logging.WARNING),
    reraise=True,
)
```

Rules:
- Retry only transient failures: `httpx.TimeoutException`, `httpx.ConnectError`, HTTP 500/502/503/504.
- Never retry 400/401/403/404 or schema errors (mark the provider unhealthy, alert in logs).
- 429: no blind retry; raise `RateLimited(retry_after)` so the breaker opens and the chain fails over.
- Keep attempts low (2 to 3). Failover to the next provider is faster than a long retry ladder.
- `wait_random_exponential` ("full jitter") vs `wait_exponential_jitter(initial, max, jitter)` (exponential plus additive jitter): either is fine; full jitter spreads load better.

## 5. Circuit breaker (own implementation)

Libraries checked:
- `aiobreaker` 1.2.0, last release 17 May 2021, classifiers list Python 3.6 (https://pypi.org/project/aiobreaker)
- `purgatory-circuitbreaker` 0.7.2, last release 18 Jan 2022, "4 - Beta" (https://pypi.org/project/purgatory-circuitbreaker/)

Both look unmaintained, and the logic is small. Write `reliability/breaker.py`:

| State | Behaviour | Transition |
|---|---|---|
| CLOSED | calls go through | N consecutive failures (default 5) or one 429/401 → OPEN |
| OPEN | calls rejected instantly (`BreakerOpen`) so the chain skips this provider | after cooldown → HALF_OPEN |
| HALF_OPEN | allow 1 probe call | success → CLOSED; failure → OPEN with cooldown doubled |

Cooldown: start 30 s, double up to 15 min; for 429 use `Retry-After` if given. Use the injected clock so tests can advance time. Expose state in `/health`.

## 6. Provider failover chains with health scoring

Config defines an ordered chain per data type, for example:

```toml
[providers.price]
chain = ["finnhub", "twelvedata", "alphavantage", "yfinance_unofficial"]
[providers.news]
chain = ["finnhub_news", "marketaux", "newsapi", "rss_yahoo"]
```

(Which providers go in the chain is the provider research topic; this section is only the mechanism.)

Health score per provider, kept in memory and snapshotted:

```
score = 0.6 * success_ewma        # EWMA of success (1) / failure (0), alpha 0.2
      + 0.3 * freshness_ratio     # share of recent results whose observed_at was fresh
      + 0.1 * latency_score       # 1.0 under 1 s, falling to 0 at the timeout
eligible = breaker != OPEN and quota_left > reserve and limiter.has_capacity()
```

Selection:
1. Walk the configured chain in order; pick the first eligible provider with score over 0.5.
2. Hysteresis: once failed over, only move back to a higher-priority provider after it passes, say, 3 successful half-open probes or 5 minutes of good score. This avoids flapping.
3. If none qualifies, try the best-scoring eligible one anyway; if all fail, serve last-known state marked stale (never blank).
4. Price sanity check: when two sources are available, an occasional cross-check catches bad ticks (for example reject a price that differs over 2% from the other source while neither shows a trading halt). A bad tick firing the 4% trigger (D-06) is worse than a slightly late tick.
5. News is fan-in, not either/or: query the top 2 healthy news providers and dedupe (D-11 vector dedupe), because "how many outlets pick it up" is part of the trigger (D-07).

## 7. Staleness tracking per data point

Every normalized record carries provenance:

```python
@dataclass(frozen=True, slots=True)
class PriceQuote:
    ticker: str
    price: Decimal
    prev_close: Decimal | None
    observed_at: datetime      # provider timestamp (UTC, tz-aware)
    fetched_at: datetime       # our wall clock (UTC)
    source: str
    session: Session           # PRE | REGULAR | POST | CLOSED
    is_extended: bool          # D-16
    is_backfill: bool = False
```

Freshness is computed at read time, not stored:

| Session | FRESH | STALE (served with flag) | DEAD (served, loud flag, health degraded) |
|---|---|---|---|
| Regular | age under 2 x poll interval | under 10 min | over 10 min |
| Extended | under 2 x poll interval | under 30 min | over 30 min |
| Closed | last regular close is always fresh | n/a | n/a |

News freshness is per provider ("last successful news poll"), not per item.

Last-known state: keep an in-memory `StateStore` and write an atomic snapshot (write temp file, `os.replace`) every 30 s to `state/last_known.json` (or a small SQLite file). Load it at start so the API has data before the first poll. This is independent of MongoDB (D-11), so a Mongo outage or an offline build box (D-23) still leaves the API usable. API responses always include `age_seconds`, `freshness` and `source`.

## 8. Laptop sleep/wake detection and backfill

Facts:
- On macOS, `time.monotonic()` and `time.perf_counter()` use `mach_absolute_time()`, which does not count sleep (https://bugs.python.org/issue41303). Python itself says behaviour across suspend is not defined.
- `time.CLOCK_UPTIME_RAW` (macOS) explicitly does not increment while asleep; `time.CLOCK_BOOTTIME` (Linux) includes suspend time (https://docs.python.org/3.11/library/time.html).
- `time.time()` (wall clock) keeps moving across sleep but can jump with NTP corrections.

Detector (portable, no native APIs, also works in Docker whose Linux VM is paused with the Mac):

```python
async def heartbeat(clock, bus, tick=5.0, gap_threshold=30.0):
    last_wall, last_mono = clock.wall(), clock.mono()
    while True:
        await clock.sleep(tick)
        wall, mono = clock.wall(), clock.mono()
        d_wall, d_mono = wall - last_wall, mono - last_mono
        # slept: wall moved much more than monotonic, or the tick overran badly
        if (d_wall - d_mono) > gap_threshold or d_wall > tick + gap_threshold:
            await bus.publish(WakeEvent(slept_from=last_wall, woke_at=wall))
        last_wall, last_mono = wall, mono
```

Using both conditions keeps it right whether or not the monotonic clock includes suspend on a given OS. Ignore negative wall jumps (clock set backwards) except to log them.

On `WakeEvent` and on process start:
1. Network gate: probe a cheap endpoint with backoff for up to about 2 minutes (Wi-Fi often needs a few seconds after wake). Do not count these failures against provider health.
2. Backfill window per stream = `[watermark, now]`, where the watermark is the last successful fetch time, persisted in the snapshot. Cap at a configurable maximum (for example 72 h, which covers a weekend).
3. Prices: fetch intraday bars (1 to 5 min) for the window from the first eligible provider that supports history; mark `is_backfill=True`; run the trigger engine over them in time order so a 4% move that happened while asleep is found.
4. News: query with `from=watermark` per ticker; dedupe against what is stored.
5. Build the "while you were away" digest (D-10) from events in the window, ranked by the trigger score; do not fire live interruptions for backfilled events.
6. Only then resume normal polling. Spread the backfill calls through the rate limiters so the backfill does not burn the daily quota (keep the reserve from section 3).

Optional macOS extra (not needed for MVP): `pyobjc` and `NSWorkspaceDidWakeNotification` give an exact wake signal, but they tie the code to macOS and do not work in Docker.

## 9. US market calendar, extended hours, UK/US DST

Library options:
- `pandas_market_calendars` 5.7.2, released 14 Dec 2026, Python 3.10+, pandas 2.3+ (https://pypi.org/project/pandas-market-calendars). Since v2.0 it mirrors the `exchange_calendars` calendars; `schedule()` returns market_open/market_close per day with early closes reflected in the close time.
- `exchange_calendars` (https://www.github.com/gerrymanoim/exchange_calendars): the maintained fork of Quantopian `trading_calendars`; `XNYS` calendar with `is_session`, `previous_session`, `next_open`, `is_open_on_minute`. I could not open its PyPI page to confirm the latest version (fetch blocked).

Recommendation: `pandas_market_calendars` (it is the more active of the two and it wraps the other), hidden behind our own interface so it can be swapped:

```python
class MarketClock(Protocol):
    def session_at(self, t: datetime) -> Session: ...          # PRE/REGULAR/POST/CLOSED
    def is_trading_day(self, d: date) -> bool: ...
    def regular_hours(self, d: date) -> tuple[datetime, datetime] | None: ...
    def next_regular_open(self, t: datetime) -> datetime: ...
```

Implementation notes:
- Precompute the schedule once per day for a rolling window (for example 400 days) and cache it; pandas is only touched at that point, not on every tick.
- Extended-hours windows come from our config: pre 04:00 to 09:30 ET, post 16:00 to 20:00 ET. Whether `pandas_market_calendars` exposes pre/post for XNYS was not confirmed on the pages I could read, so do not depend on it.
- Early-close days: regular session ends 13:00 ET. ICE says NYSE Arca and the other late sessions close at 17:00 ET on those days (https://ir.theice.com/press/news-details/2025/NYSE-Group-Announces-2026-2027-and-2028-Holiday-and-Early-Closings-Calendar/default.aspx). Config: on early-close days post = 13:00 to 17:00 ET.
- Do all market maths in `ZoneInfo("America/New_York")`, quiet hours (D-17) in `ZoneInfo("Europe/London")`, store UTC. Never write "market opens 14:30 UK" anywhere. Add the `tzdata` pip package so slim containers have the zone database.

Relevant NYSE dates (ICE press release above):

| Date | What | UK time of regular close |
|---|---|---|
| Thu 24 Dec 2026 | Early close 13:00 ET | 18:00 |
| Fri 25 Dec 2026 | Closed | |
| Fri 1 Jan 2027 | Closed | |
| Mon 18 Jan, Mon 15 Feb, Fri 26 Mar 2027 | Closed (MLK, Presidents, Good Friday) | |
| Mon 31 May, Fri 18 Jun, Mon 5 Jul, Mon 6 Sep 2027 | Closed | |
| Thu 25 Nov 2027 | Closed; Fri 26 Nov early close 13:00 ET | 18:00 |
| Fri 24 Dec 2027 | Closed (Christmas observed) | |

UK/US DST mismatch in 2027 (computed with `zoneinfo`):

| Period | London ahead of New York | NYSE regular hours in UK time |
|---|---|---|
| 1 Jan to 13 Mar | 5 h | 14:30 to 21:00 |
| 14 Mar to 27 Mar | 4 h | 13:30 to 20:00 |
| 28 Mar to 30 Oct | 5 h | 14:30 to 21:00 |
| 31 Oct to 6 Nov | 4 h | 13:30 to 20:00 |
| 7 Nov to 31 Dec | 5 h | 14:30 to 21:00 |

Tests must cover at least: 24 Dec 2026 early close, 25 Dec closed, a weekend, both mismatch windows, the DST switch Sundays, and a pre-market minute on an early-close day.

## 10. Config management

`pydantic-settings` (docs: https://docs.pydantic.dev/latest/concepts/pydantic_settings/; I could not open this page in this session, so check exact class names at build time):

- `Settings(BaseSettings)` with `model_config = SettingsConfigDict(env_prefix="NE_", env_file=".env", env_nested_delimiter="__")`.
- Secrets only from env / `.env` as `SecretStr` (provider API keys, Mongo URI, Anthropic key). `.env` is gitignored; ship `.env.example`.
- Non-secret config in `config.toml` (tickers, thresholds 4% / 1.5%, quiet hours, poll cadences, provider chains, limits), loaded through a TOML settings source via `settings_customise_sources` so env overrides file.
- Validate at start and exit non-zero with a clear message if invalid (launchd and Docker will show it). Log the effective config with secrets masked.
- Inside Docker, the same `config.toml` is mounted and keys come from `--env-file`.

## 11. Structured logging

`structlog` (https://www.structlog.org/en/stable/logging-best-practices.html, not opened in this session):
- JSON lines to stdout in production (`JSONRenderer`), pretty console renderer when a TTY is attached.
- `structlog.contextvars.bind_contextvars(provider=..., ticker=..., poll_id=...)` inside each poll so every line has context.
- One event per fetch: `fetch.ok` / `fetch.fail` with provider, latency_ms, http_status, attempt, breaker_state. These double as the raw material for the health score and for D-14 recording.
- Under launchd, stdout/stderr go to files via the plist; rotate with `newsyslog` or by size inside the app (`RotatingFileHandler`). Under Docker, stdout only.

## 12. Health endpoints

| Endpoint | Purpose | Content |
|---|---|---|
| `GET /healthz` | liveness (Docker, launchd scripts) | 200 if heartbeat ran within 3 x tick and the supervisor is alive, else 503 |
| `GET /health` | detail for humans and the future UI | version, uptime, last wake gap, per provider: breaker state, score, last success, quota used/left; per ticker: last price, age, freshness, source; queue depths |
| `GET /state` | last-known state (D-04 reads) | always 200 with data plus freshness flags, even when every provider is down |

Note: `/healthz` should stay 200 when providers are down but the process is fine; provider trouble is "degraded", shown in `/health`, not a reason for Docker to restart the container.

## 13. Docker on Apple Silicon

- Base `python:3.12-slim` (official image is multi-arch, so on an M-series Mac it runs natively as arm64).
- Build for the cloud with `docker buildx build --platform linux/amd64,linux/arm64 .` Docker Desktop uses the containerd image store by default, so multi-platform builds work without setup; amd64 is built under QEMU emulation, which is slower but fine for a pure-Python image (https://docs.docker.com/build/building/multi-platform/).
- Avoid dependencies without arm64 wheels. pandas, numpy, pydantic-core and httpx all ship arm64 wheels; check `pymongo` and any NLP extras at build time.
- Non-root user, `WORKDIR /app`, volume for `/app/state` (snapshot, quota counters, recordings).
- `HEALTHCHECK CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).status==200 else 1)"` (slim images do not include curl).
- Compose: `restart: unless-stopped`, `env_file: .env`, mount `config.toml` read-only.
- The Docker Desktop VM pauses when the Mac sleeps, so the wake detector and backfill are still needed in the container.

## 14. Running as a launchd agent on macOS

Key plist facts (launchd.plist man page, https://keith.github.io/xcode-man-pages/launchd.plist.5.html):
- `KeepAlive` true keeps the job running; `SuccessfulExit` false restarts only after a non-zero exit. It implies `RunAtLoad`.
- `ThrottleInterval` defaults to 10 s (minimum gap between spawns).
- `NetworkState` under KeepAlive is no longer implemented, so the app must handle "no network" itself (section 8).
- `StartCalendarInterval` coalesces missed runs into one on wake; not useful for a long-running service, so do not use it.
- `ProcessType`: leave default (Standard); `Background` may throttle CPU and timers.

`~/Library/LaunchAgents/com.newsengine.engine.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.newsengine.engine</string>
  <key>ProgramArguments</key><array>
    <string>/Users/USER/code/newsengine/.venv/bin/python</string>
    <string>-m</string><string>newsengine</string>
  </array>
  <key>WorkingDirectory</key><string>/Users/USER/code/newsengine</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>/Users/USER/code/newsengine/logs/engine.out.log</string>
  <key>StandardErrorPath</key><string>/Users/USER/code/newsengine/logs/engine.err.log</string>
  <key>EnvironmentVariables</key><dict><key>NE_ENV</key><string>local</string></dict>
</dict></plist>
```

Operational notes:
- Use absolute paths and the venv's python directly; no `activate` needed (https://discuss.python.org/t/running-python-scripts-at-startup-and-in-background-launchd-macos/79855). Secrets stay in `.env` in the working directory, not in the plist.
- Load: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.newsengine.engine.plist`; restart: `launchctl kickstart -k gui/$(id -u)/com.newsengine.engine`; unload: `launchctl bootout gui/$(id -u)/com.newsengine.engine`.
- Ship a `scripts/install_launchd.sh` that fills in paths. Check that the out/err paths are not swapped (a common mistake noted in that thread).
- launchd will not wake the Mac; the engine simply catches up on wake (D-10).

## 15. Recommended module layout

```
newsengine/
  __main__.py            # asyncio.run(main()): config, logging, app, uvicorn
  config.py              # pydantic-settings models, TOML + .env loading
  logging.py             # structlog setup
  clock.py               # Clock protocol, SystemClock
  market/
    calendar.py          # MarketClock (pandas_market_calendars wrapper)
    sessions.py          # Session enum, extended windows, quiet hours (London)
  models.py              # PriceQuote, PriceBar, NewsItem, WakeEvent, Freshness
  providers/
    base.py              # PriceProvider, NewsProvider Protocols, error types
    registry.py          # name -> factory, built from config
    price/finnhub.py, price/twelvedata.py, ...
    news/finnhub_news.py, news/marketaux.py, news/rss.py, ...
  reliability/
    limiter.py           # per-provider AsyncLimiter + persisted daily quota
    retry.py             # tenacity policies, error classification
    breaker.py           # CircuitBreaker
    health.py            # HealthScore (EWMA), ProviderHealth
    chain.py             # FailoverChain[T]
  ingest/
    scheduler.py         # next-due logic per session
    pollers.py           # PricePoller, NewsPoller
    wake.py              # heartbeat + WakeEvent
    backfill.py          # watermarks, window backfill
  state/
    store.py             # in-memory StateStore + freshness
    snapshot.py          # atomic JSON/SQLite snapshot
    recorder.py          # D-14: JSONL recording of raw + normalized data
  engine/                # triggers, scoring, digest (other topics)
  api/
    app.py               # FastAPI, lifespan starts Supervisor
    routes.py            # /healthz /health /state /events
  supervisor.py          # supervised tasks, startup/shutdown
tests/
  fakes/clock.py, fakes/providers.py
  fixtures/recorded/<provider>/<date>.jsonl
  unit/..., integration/...
```

## 16. Provider adapter interface

```python
from typing import Protocol, runtime_checkable, Sequence
from datetime import datetime

class ProviderError(Exception): ...
class TransientError(ProviderError): ...        # retry
class RateLimited(ProviderError):                 # open breaker, fail over
    def __init__(self, retry_after: float | None = None): self.retry_after = retry_after
class AuthError(ProviderError): ...              # do not retry, mark unhealthy
class BadData(ProviderError): ...                # schema/sanity failure

@runtime_checkable
class Provider(Protocol):
    name: str
    capabilities: frozenset[str]   # {"quote", "bars", "extended_hours", "news", "news_since"}
    async def ping(self) -> bool: ...
    async def aclose(self) -> None: ...

@runtime_checkable
class PriceProvider(Provider, Protocol):
    async def get_quotes(self, tickers: Sequence[str]) -> list[PriceQuote]: ...
    async def get_bars(self, ticker: str, start: datetime, end: datetime,
                       interval: str = "5m") -> list[PriceBar]: ...   # for backfill

@runtime_checkable
class NewsProvider(Provider, Protocol):
    async def get_news(self, tickers: Sequence[str], since: datetime,
                       until: datetime | None = None) -> list[NewsItem]: ...
```

Rules for adapters:
- Adapters only translate: HTTP call, map errors to the types above, normalize to our models with UTC tz-aware timestamps and `source=self.name`. No retries, limits or breakers inside adapters; those wrap them in `reliability/` so every provider behaves the same.
- Adapters take an injected `httpx.AsyncClient` and an optional `Recorder` (D-14 records the raw response and the normalized output).
- `capabilities` lets the chain skip providers that cannot do what is needed (for example bars for backfill, or extended-hours quotes for D-16).

Chain wrapper used by pollers:

```python
class FailoverChain(Generic[P]):
    async def call(self, op: Callable[[P], Awaitable[T]], need: str) -> tuple[T, str]:
        for p in self.ordered_eligible(need):        # breaker, quota, limiter, score
            try:
                async with self.limiter[p.name]:
                    result = await self.retry(op, p)
                self.health[p.name].ok(latency)
                return result, p.name
            except RateLimited as e:
                self.breaker[p.name].trip(e.retry_after)
            except ProviderError:
                self.health[p.name].fail(); self.breaker[p.name].record_failure()
        raise AllProvidersFailed(need)               # caller serves last-known state
```

## 17. Faking providers and time in tests

- `Clock` protocol (`now()`, `wall()`, `mono()`, `async sleep(s)`); `SystemClock` for real use, `FakeClock` for tests. `FakeClock.advance(seconds, sleep_gap=False)` moves both clocks; `advance(..., sleep_gap=True)` moves only wall time, which simulates laptop sleep and must produce exactly one `WakeEvent`. `FakeClock.sleep()` awaits a future that resolves when the fake time passes its deadline, so tests run instantly. Everything time-based (scheduler, breaker cooldowns, freshness, quotas, quiet hours) takes the clock by injection.
- Avoid patching global time for asyncio code; injection is more reliable than `freezegun` / `time-machine` with event loops. `time-machine` is fine for pure functions such as calendar maths if wanted.
- `ScriptedPriceProvider` / `ScriptedNewsProvider`: take a list of steps (`ok(data)`, `raise TransientError`, `raise RateLimited(30)`, `delay(5)`) to test retries, breakers, failover order and hysteresis deterministically.
- `ReplayProvider`: reads recorded JSONL (`tests/fixtures/recorded/<provider>/<date>.jsonl`, each line `{fetched_at, request, raw, normalized}`) and answers queries as of the fake clock's time. This is the D-14 replay path for tuning triggers on recorded days and the D-23 offline build path.
- HTTP-level adapter tests: `respx` mocks `httpx` (https://github.com/lundberg/respx); feed it saved raw responses, including real error bodies (429 with Retry-After, 500, malformed JSON). `pytest-httpx` is an alternative.
- `pytest` + `pytest-asyncio` (or `anyio`) for async tests.
- Must-have scenarios: primary 429 → fails over within one poll; all providers down → `/state` still returns last-known with `freshness=dead`; 3 h sleep gap → single backfill over the gap and a digest, no live alerts; restart mid-day → snapshot loaded before first poll; 24 Dec 2026 early close; daily quota exhaustion reserved for backfill.

## Sources

- aiolimiter: https://pypi.org/project/aiolimiter , https://aiolimiter.readthedocs.io/en/stable/
- tenacity API: https://tenacity.readthedocs.io/en/stable/api.html , https://github.com/jd/tenacity
- APScheduler version history: https://apscheduler.readthedocs.io/en/latest/versionhistory.html ; 4.x alpha listing: https://newreleases.io/project/pypi/APScheduler/release/4.0.0a6
- aiobreaker: https://pypi.org/project/aiobreaker ; purgatory: https://pypi.org/project/purgatory-circuitbreaker/
- macOS monotonic clock and sleep: https://bugs.python.org/issue41303 ; Python time module: https://docs.python.org/3.11/library/time.html
- pandas_market_calendars: https://pypi.org/project/pandas-market-calendars ; exchange_calendars: https://www.github.com/gerrymanoim/exchange_calendars
- NYSE 2026 to 2028 holidays and early closes (ICE): https://ir.theice.com/press/news-details/2025/NYSE-Group-Announces-2026-2027-and-2028-Holiday-and-Early-Closings-Calendar/default.aspx
- launchd.plist man page: https://keith.github.io/xcode-man-pages/launchd.plist.5.html ; Apple guide: https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatinglaunchdJobs.html ; Python Discourse thread: https://discuss.python.org/t/running-python-scripts-at-startup-and-in-background-launchd-macos/79855
- Docker multi-platform builds: https://docs.docker.com/build/building/multi-platform/
- FastAPI lifespan: https://fastapi.tiangolo.com/advanced/events/
- pydantic-settings: https://docs.pydantic.dev/latest/concepts/pydantic_settings/
- structlog: https://www.structlog.org/en/stable/logging-best-practices.html
- respx: https://github.com/lundberg/respx

## Not verified in this session (fetch blocked or page silent)

- APScheduler PyPI page (current 4.x status), exchange_calendars PyPI page (latest version), pydantic-settings docs (exact TOML source class name), structlog best-practices page. Recommendations above do not depend on these details, but the builder should confirm names at install time.
- Whether `pandas_market_calendars` exposes NYSE pre/post windows; we define extended hours ourselves anyway.
- Specific free-tier rate limits per provider: covered by the provider research topics, deliberately not repeated here.
