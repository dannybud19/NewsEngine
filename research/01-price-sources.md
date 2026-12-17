# Research 01: Price data sources

Status: researched 17 Dec 2026. Scope: free tiers only (D-03), 5 tickers (NVDA, AAPL, MSFT, GOOGL, AMZN, D-01), availability over latency (D-02), at least two sources with failover (D-05), pre-market and after-hours tracked (D-16).

Confidence key: **[V]** verified on the provider's own page or docs. **[3P]** from a third-party page (often a competitor or review site, dated where known). **[?]** uncertain, needs a live test with a real key.

## TL;DR

| Role | Source | Why | Calls/day at chosen cadence |
|---|---|---|---|
| Primary | Finnhub `/quote` | 60 calls/min free, real-time US, returns `pc` (previous close) and `dp` (% change) directly | ~4,800 (5 tickers every 60 s, 16 h/day) |
| Secondary | Alpaca `/v2/stocks/snapshots` (IEX feed) | 200 calls/min free, one call covers all 5 tickers, includes `prevDailyBar` | ~1,080 (every 30 s, 08:00 to 17:00 ET only) |
| Tertiary / extended hours | yfinance (Yahoo, unofficial) | Only free option found that reliably shows pre-market (04:00 to 09:30 ET) and post-market (16:00 to 20:00 ET) prices | ~192 (1 batched call every 5 min, 16 h/day) |
| Emergency / cross-check | Twelve Data `/quote` | 800 credits/day, real-time US, but no pre/post data on free tier | 0 normally; up to ~160 batched calls/day only when the others fail |

Ruled out for live prices: Massive/Polygon free (end-of-day only), Alpha Vantage free (25/day, no real-time), FMP free (250/day, end-of-day), EODHD free (20/day). Tiingo is a plausible backup but key pages could not be verified this session.

Biggest gap: **free extended-hours coverage**. Alpaca's free IEX feed only sees 08:00 to 17:00 ET. Twelve Data free has no pre/post. Finnhub's free `/quote` extended-hours behaviour is not documented. yfinance is the only free source that clearly exposes pre/post prices, and it is unofficial and rate-limit prone. Needs a live test (see Open questions).

## Candidate comparison

| Provider | Free limit | Live price | REST / WebSocket | Extended hours (free) | Previous close | Python client | ToS for personal use |
|---|---|---|---|---|---|---|---|
| Finnhub | 60 calls/min [3P] | Real-time US trades [3P] | REST `/quote`; WebSocket trades, up to 50 symbols [3P] | Not documented [?] | Yes, `pc` field in `/quote` [V: client schema] | `finnhub-python` (official) | Free plan intended for personal use [?] |
| Alpaca (Basic) | 200 calls/min (historical API) [V] | Real-time, IEX exchange only [V] | REST snapshots/latest; WebSocket 30 equity symbols [V] | Partial: IEX trades 08:00 to 17:00 ET only, nothing outside [3P: Alpaca forum] | Yes, `prevDailyBar` in snapshot [V: Alpaca learn page] | `alpaca-py` (official) | Free with an Alpaca account (paper is fine) |
| Twelve Data (Basic) | 8 credits/min, 800/day [V] | "Real-time US equities and ETFs" [V] | REST; WebSocket only 8 trial credits [V] | No, "Pre/post data: No" [V] | Yes, `previous_close` in `/quote` [?] | `twelvedata` (official) | Personal / internal non-display only, not commercial [V] |
| Massive (ex Polygon) Stocks Basic | 5 req/min [V] | End-of-day only; day available from 20:15 ET [V] | REST only on free | No intraday at all [V] | Yes (prev day aggs) but only after close | `massive` / `polygon-api-client` | Free personal |
| Alpha Vantage | 25 req/day [V] | No real-time on free; quote showed previous session close in testing [3P] | REST | No | Yes (`GLOBAL_QUOTE`) | `alpha_vantage` (community) | Realtime needs premium even for personal use [V] |
| Financial Modeling Prep (Basic) | 250 calls/day [V] | End-of-day [V] (one review saw a current quote [3P], contradictory) | REST; no WebSocket listed | No | Yes (`previousClose` in quote) | Community wrappers | "Licence - Personal" [V] |
| Tiingo | 50 req/hour, 1,000/day, 500 unique symbols/month [3P] | IEX real-time on free plan [3P] | REST `/iex`; WebSocket IEX | Likely IEX hours only (same constraint as Alpaca) [?] | Yes, `prevClose` in IEX endpoint [?] | `tiingo` (community, maintained) | Free personal [?] |
| yfinance (Yahoo, unofficial) | Unpublished; IP blocks after bursts [3P] | Near real-time (Yahoo's own display delay) [?] | Scraped REST; `yf.WebSocket` exists in recent versions [?] | Yes, Yahoo shows pre/post market prices [?] | Yes (`previousClose`, `regularMarketPreviousClose`) | `yfinance` | Yahoo data "for personal use only", research/education; no commercial use without permission [3P quoting README] |
| EODHD | 20 calls/day [3P] | ~15 min old in testing [3P] | REST | No | Yes | `eodhd` | Free personal |

Symbols coverage: all candidates cover the five large-cap NASDAQ names. FMP free restricts many endpoints to a fixed symbol list ("AAPL, TSLA, AMZN (+84 more)") [V]; the other four tickers were not confirmed to be in it.

## Notes per provider

### Finnhub (recommended primary)
- 60 calls/min free; WebSocket real-time trades for up to 50 symbols (Massive comparison page citing Finnhub pricing, Geekflare test Nov 2026).
- `/quote?symbol=X` returns `c` (current), `d` (change), `dp` (% change), `h`, `l`, `o`, `pc` (previous close), `t`. So the % move vs previous close comes for free with no second call.
- Candles and many non-US endpoints return 403 on free (Massive comparison, Geekflare).
- Reliability: widely used by hobby projects; occasional 429s past the limit. Rate limit headers can be read to back off.
- Finnhub's own pricing and docs pages are JavaScript-rendered and could not be read by the fetch tool, so the 60/min figure is via third parties. One docs URL was blocked by a permission timeout (see Blocked URLs).

### Alpaca Market Data, Basic plan (recommended secondary)
- Free, default on paper and live accounts. Equities "only the IEX exchange"; historical calls 200/min; WebSocket 30 equity subscriptions (Alpaca docs).
- Latest and snapshot endpoints work on the free plan with the default `iex` feed; SIP requires a paid plan for the last 15 minutes (Alpaca Market Data FAQ).
- `GET /v2/stocks/snapshots?symbols=NVDA,AAPL,MSFT,GOOGL,AMZN` returns `latestTrade`, `latestQuote`, `minuteBar`, `dailyBar`, `prevDailyBar` per symbol: one call for all five, previous close included.
- Caveat 1: IEX is a small share of US volume, so the last IEX trade can lag the consolidated price, especially on thin bars. Fine for a 4% trigger, less good for 1.5%.
- Caveat 2: "The IEX exchange is only open from 8:00-17:00 ET. There is no IEX data outside of those hours" (Alpaca forum staff answer). So Alpaca free misses 04:00 to 08:00 and 17:00 to 20:00 ET.

### Twelve Data (emergency fallback)
- Basic: 8 credits/min, 800/day, "Real-time US equities and ETFs", personal non-display use only, Pre/post data "No" (Twelve Data pricing page).
- Batch `/quote` costs 1 credit per symbol, so one 5-ticker call = 5 credits and must stay under 8 credits/min. 800/day = 160 such calls. [?] confirm credit cost per symbol on batch.
- Best used only when Finnhub and Alpaca both fail, or as a once-an-hour sanity cross-check.

### yfinance (tertiary, extended-hours filler)
- Unofficial scraper of Yahoo; Yahoo publishes no limits and blocks IPs after bursts. Recurrent "Too Many Requests" waves (May 2025, Jan 2026) in the yfinance GitHub discussions; maintainer advice is to cache and fetch less.
- Data is described as "for personal use only" and the library as "for research and education" (yfinance README, as quoted by Massive). Fine for a personal laptop tool; never make it the only source.
- Useful because Yahoo quote data includes `preMarketPrice` and `postMarketPrice` plus `regularMarketPreviousClose`. [?] Confirm field names on the current yfinance version.
- Keep it gentle: 1 batched call for 5 tickers every 5 minutes, with exponential backoff and a long cooldown on 429.

### Massive (Polygon), Alpha Vantage, FMP, EODHD (not for live use)
- Massive Stocks Basic: 5 req/min, end-of-day only, a day's bars available from 20:15 ET, 403 before that (Massive knowledge base). Useful only as a daily previous-close reconciliation source.
- Alpha Vantage: 25 req/day; realtime and 15-min delayed US data need a premium plan even for personal use.
- FMP Basic: 250/day, end-of-day, personal licence, symbol-restricted.
- EODHD: 20/day.

### Tiingo (possible future backup)
- Third-party figures: 50 req/hour, 1,000/day, 500 unique symbols/month, IEX real-time on free. At 50/hour a 5-ticker batch call every 2 minutes (30/hour) would fit. Tiingo's own pages could not be read this session (permission timeout). Treat as unverified; good candidate if Finnhub or Alpaca disappoints.

## Recommended polling strategy

Session windows (US Eastern): pre-market 04:00 to 09:30, regular 09:30 to 16:00, after-hours 16:00 to 20:00. Overnight 20:00 to 04:00: no polling (D-02 says stale beats broken; serve the cached last state). Weekends and NYSE holidays: no polling. Active window = 16 h/day.

| Source | Endpoint | Cadence | Calls per cycle | Calls/day (16 h) | Free limit | Headroom |
|---|---|---|---|---|---|---|
| Finnhub | `/quote` x5 tickers | every 60 s | 5 | 5 x 960 = 4,800 (regular + ext) | 60/min = 86,400/day | uses 5/min of 60/min (8%) |
| Alpaca | `/v2/stocks/snapshots` (all 5) | every 30 s, 08:00 to 17:00 ET only | 1 | 1 x 1,080 = 1,080 | 200/min | uses 2/min of 200/min (1%) |
| yfinance | batched quote for 5 tickers | every 5 min | 1 | 192 | unknown | keep low; backoff on 429 |
| Twelve Data | batch `/quote` (5 credits) | only on failover, max every 2 min | 5 credits | 0 normally; cap at 150 calls = 750 credits | 800 credits/day, 8/min | reserve |

(Even polling Finnhub every 15 s all 16 h would be 20/min and 19,200/day, still inside 60/min.)

Failover logic (proposal for the planner, not a decision):
1. Each poll cycle, ask the primary. If it errors, times out (say 5 s), returns 429, or returns stale data (`t` older than N minutes during an active session), mark it unhealthy and use the next source in order. Health checks retry the primary with backoff.
2. Price outside 08:00 to 17:00 ET: Alpaca has no data, so the chain is Finnhub, then yfinance, then Twelve Data (which also lacks pre/post, so it only helps during regular hours).
3. Previous close: take it from the same source as the live price when possible (`pc`, `prevDailyBar.c`, `previousClose`), and reconcile once a day against a second source. A mismatch over 0.5% should be logged, since a wrong previous close creates false 4% alerts.
4. Always store `source`, `fetched_at`, and `session` (pre / regular / post) with each tick so moves can be labelled extended (D-16) and replays (D-14) know which feed produced them.
5. Cache the last good quote per ticker in Mongo (D-05); the API never returns empty.

## WebSocket options for later

| Provider | Free WebSocket | Symbols | Notes |
|---|---|---|---|
| Finnhub | Yes, real-time trades | up to 50 | Best free stream for 5 tickers; extended-hours coverage [?] |
| Alpaca | Yes, IEX trades/quotes/bars | 30 | Only 08:00 to 17:00 ET on IEX; `alpaca-py` has a ready stream client |
| Tiingo | IEX top-of-book stream | [?] | Unverified this session |
| Twelve Data | 8 trial credits only | n/a | Not usable on free |
| yfinance | `yf.WebSocket` in recent versions | [?] | Unofficial; verify before relying on it |

Stream approach for v2: Finnhub WebSocket as the live feed, REST polling kept running at a slow cadence as the heartbeat and fallback.

## Open questions (need a real key and a live test)

1. Does Finnhub free `/quote` update during pre-market and after-hours, or does `c` freeze at the 16:00 close? This decides whether we need yfinance for extended hours at all. Test on a weekday at 05:00 to 09:00 ET (10:00 to 14:00 UK).
2. Does the Finnhub free WebSocket send extended-hours trades?
3. Exact Twelve Data credit cost of a batch `/quote` for 5 symbols, and whether free US quotes are truly real-time (one test saw under 1 minute old).
4. Current yfinance field names for pre/post price and their delay.
5. Tiingo free plan details from Tiingo's own page.
6. Finnhub free ToS wording for personal use (pricing page not machine-readable).

## Blocked or unreadable URLs this session

- https://finnhub.io/docs/api/rate-limit (permission timeout)
- https://finnhub.io/pricing and https://www.finnhub.io/docs/api (JavaScript-rendered, no content)
- https://www.tiingo.com/products/iex-api and https://www.tiingo.com/documentation/websockets/iex (permission timeout)
- https://docs.alpaca.markets/docs/historical-stock-data-1 (permission timeout)

## Sources

- Alpaca, About Market Data API: https://docs.alpaca.markets/docs/about-market-data-api
- Alpaca, Market Data FAQ: https://docs.alpaca.markets/docs/market-data-faq
- Alpaca, Snapshot API guide: https://alpaca.markets/learn/snapshot-api
- Alpaca forum, real-time data hours (IEX 08:00 to 17:00 ET): https://forum.alpaca.markets/t/real-time-data-hours/14977
- Twelve Data pricing: https://twelvedata.com/pricing.md
- Massive, free Basic plan previous-day data: https://massive.com/knowledge-base/article/on-the-free-basic-plan-when-can-i-pull-the-previous-trading-days-data
- Massive, REST request limits: https://massive.com/knowledge-base/article/what-is-the-request-limit-for-massives-restful-apis
- Massive vs Finnhub (third party, competitor): https://massive.com/compare/massive-vs-finnhub.md
- Massive vs Tiingo (third party, competitor): https://massive.com/compare/massive-vs-tiingo.md
- Massive vs yfinance (third party, competitor): https://massive.com/compare/massive-vs-yfinance.md
- Alpha Vantage premium: https://www.alphavantage.co/premium/
- Alpha Vantage realtime data policy: https://alphavantage.co/realtime_data_policy
- FMP pricing: https://site.financialmodelingprep.com/api/pricing-md
- Finnhub Quote schema (Rust client): https://docs.rs/crate/finnhub/0.2.2/source/src/models/stock/price.rs
- stockfeed Finnhub provider notes: https://fuzzyalej.github.io/stockfeed/providers/finnhub
- Geekflare, 12 Best Stock Market APIs 2026 (tests run 9 Nov 2026): https://geekflare.com/guides/best-stock-market-api/
- yfinance rate limit discussion: https://github.com/ranaroussi/yfinance/discussions/2431
