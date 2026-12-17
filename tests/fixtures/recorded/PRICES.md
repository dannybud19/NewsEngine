# Price fixtures (P3)

**Status: synthetic** (see README.md in this folder): hand-written from the documented
response shapes in research 01. Replace with real scrubbed recordings after the first live run,
keeping the file names so the tests still find them.

| File | Shape | Used by |
|---|---|---|
| `finnhub/quote_NVDA.json` | `/api/v1/quote`: `c, d, dp, h, l, o, pc, t` (unix s), `t` = 2026-12-17 14:59:55 UTC | `tests/providers/price/test_finnhub.py` |
| `finnhub/quote_unknown.json` | what Finnhub returns for an unknown symbol: all zeros, `d`/`dp` null | same |
| `finnhub/error_429.json` | 429 body (sent with `Retry-After`) | same |
| `alpaca/snapshots_5.json` | `/v2/stocks/snapshots?feed=iex`: `{SYM: {latestTrade, latestQuote, minuteBar, dailyBar, prevDailyBar}}` for the 5 watched tickers, nanosecond RFC 3339 times | `test_alpaca.py`, `test_service.py` |
| `alpaca/snapshots_stale.json` | same, but `latestTrade.t` from the previous evening (what IEX shows outside 08:00 to 17:00 ET) | `test_alpaca.py` |
| `alpaca/bars_NVDA_5m.json` | `/v2/stocks/NVDA/bars?timeframe=5Min`: `bars[{t,o,h,l,c,v,n,vw}]`, `next_page_token` | `test_alpaca.py` |
| `yfinance/quote_pre.json` | `{SYM: Ticker.info subset}` with `preMarketPrice`/`preMarketTime` at 05:59 ET | `test_yfinance.py` |
