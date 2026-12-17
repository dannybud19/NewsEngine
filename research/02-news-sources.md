# Research 02: news data sources

Status: researched 17 Dec 2026 (overnight). Scope: free ways to get company news for NVDA, AAPL, MSFT, GOOGL, AMZN fast enough to alert before the price fully moves. Constraints from docs/DECISIONS.md: free tiers only (D-03), availability over latency (D-02), at least two sources per data type with failover (D-05), judge news by type plus how many outlets pick it up (D-07).

Confidence key: **Doc** = read on the provider's own page or spec. **3P** = third-party write-up, not confirmed on the provider's page. **Verify** = could not confirm tonight; the builder should check with a live key before relying on it.

## 1. TL;DR

| Role | Source | Why |
|---|---|---|
| Primary (media news) | Finnhub `company-news` (+ `news` market feed) | Free, 60 calls/min, per-ticker, 1 year history, near-real-time aggregation |
| Primary (company-originated, highest signal) | SEC EDGAR (8-K, Form 4) + each company's own newsroom / IR RSS | Free, official, earliest possible source for earnings, CEO exits, deals. Not a vendor that can disappear |
| Secondary (failover for media news) | Massive (ex-Polygon) `/v2/reference/news` + Yahoo Finance per-ticker RSS | Massive: structured, multi-ticker tags, per-ticker sentiment, but updated only hourly. Yahoo: fast but unofficial |
| Tertiary (on-demand enrichment, tight quotas) | GDELT DOC API, Google News RSS, Marketaux, Alpha Vantage NEWS_SENTIMENT | Used only when a candidate event fires, to count distinct outlets and get a second sentiment opinion |
| Rejected for MVP | NewsAPI.org, Tiingo news, Benzinga direct, PR Newswire / Business Wire wire feeds | 24h delay / dev-only, not on free plan, no free tier, no ticker filter |

Polling budget for the recommended schedule: about 6,900 scheduled calls/day across all sources, peak about 6 calls/min, every source well inside its free limit (section 5).

## 2. Source-by-source evaluation

### 2.1 Comparison table

| Source | Free limit | Ticker filter / tagging | Latency (to us) | Fields we get | Personal-use ToS | History |
|---|---|---|---|---|---|---|
| Finnhub company-news | 60 calls/min free (3P, widely cited); hard cap 30 calls/s on all plans; 429 on breach (Doc, spec) | One symbol per call; "North American companies only" (Doc). `related` = queried symbol only. Tagging is loose: includes market wraps and listicles that merely mention the name | Near real time (minutes). Verify by recording | `id, category, datetime (unix), headline, source, summary, url, image, related` | Free key for personal use; no redistribution (Verify ToS text) | 1 year on free (Doc, spec) |
| Finnhub market news (`/news?category=general\|merger`) | Same budget | None (general feed). `minId` param for incremental pulls | Near real time | Same as above | Same | Recent only |
| Finnhub press-releases, news-sentiment | n/a | n/a | n/a | n/a | Premium only (Doc, spec) | n/a |
| SEC EDGAR | 10 requests/s per user across all machines; IP block on breach, reported 10 min to 24 h (Doc + 3P) | Exact: by CIK and form type. Zero false positives | Filings accepted 06:00 to 22:00 ET business days; "latest filings" updated every few minutes (3P). 8-K filed after 17:30 ET and Forms 3/4/5 after 22:00 ET are disseminated next business day (Doc) | Atom: form type, company, CIK, filed time, accession, link. Submissions JSON: full filing list with `acceptanceDateTime`, `items` (8-K item codes) | Public domain data; must send a declared User-Agent `Name email@domain` (Doc) | All filings since 1990s |
| Company newsroom / IR RSS | No stated limit; be polite (1 req / 5 min per feed) | Exact (one company per feed) | Same minute as release (earnings go out ~16:00 to 16:30 ET) | title, link, pubDate, description | Public feeds meant for subscription | Last 10 to 50 items |
| Massive (Polygon) `/v2/reference/news` | Stocks Basic $0: 5 calls/min, individual use only (Doc) | `ticker=` filter; each article lists all `tickers` it covers plus per-ticker `insights` | **Updated hourly on every plan** (Doc). Too slow to be primary | `id, title, description, article_url, author, publisher{name, homepage_url}, published_utc, tickers[], keywords[], insights[{ticker, sentiment, sentiment_reasoning}]` | Individual use (Doc) | 2 years on Basic, data from 2016 (Doc) |
| Yahoo Finance per-ticker RSS `feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA&region=US&lang=en-US` | Unofficial, no stated limit | Per ticker, comma list allowed; up to 20 items per feed (3P). Includes some market-wide pieces | Minutes | title, link, pubDate, description, guid. No clean outlet field | Unofficial, no API agreement. General Yahoo news RSS feeds went 404 on 6 Oct 2026 (3P) so this could vanish | ~20 items |
| Marketaux `/v1/news/all` | **25 requests/day, 3 articles per request** (Doc, pricing page Dec 2026; older write-ups say 100/day) | `symbols=` multi; entity `match_score`, per-entity `sentiment_score` (-1 to 1), `highlights` | "Instant news access" (Doc), unmeasured | `uuid, title, description, snippet, url, source (domain), published_at, entities[], similar[]` | Not stated on pricing page (Verify) | Searchable archive (limit x page up to 20,000) |
| Alpha Vantage NEWS_SENTIMENT | **25 requests/day** (Doc) | `tickers=` (multiple tickers are ANDed: article must mention all, so one call per ticker); per-ticker `relevance_score` and sentiment | Unmeasured, reports range from minutes to hours (Verify) | `title, url, time_published, authors, summary, source, source_domain, topics, overall_sentiment_score/label, ticker_sentiment[{ticker, relevance_score, ticker_sentiment_score/label}]`; limit up to 1000 per call (3P mirror of docs) | Free key under AV ToS (Verify) | Back to 2022 per AV marketing (Verify) |
| GDELT DOC 2.0 API `api.gdeltproject.org/api/v2/doc/doc` | No key. One request per 5 s, enforced with 429 (3P test) | None: keyword query. Supports `domain:`, `sourcelang:`, `sourcecountry:` | 15-minute update cycle (Doc for raw files; DOC API assumed same) | ArtList JSON: `url, title, seendate, domain, language, sourcecountry` | Free for any use with attribution to GDELT (3P quoting GDELT) | Rolling 3 months by default (Doc) |
| Google News RSS `news.google.com/rss/search?q=...&hl=en-US&gl=US&ceid=US:en` | No published limit. A few dozen requests 3 s apart triggered 429 + CAPTCHA (3P test) | None: keyword. Supports `when:1h`, `site:`, `intitle:`, `OR`, `-` | Minutes to ~1 h | title, link (Google redirect URL, not publisher), pubDate, `source` (publisher name + homepage) | Feed notice allows personal, non-commercial use in a feed reader; Google ToS forbid automated access ignoring robots.txt (3P). Grey area | ~100 items max, no paging |
| NewsAPI.org | 100 req/day **but 24-hour article delay, development only, not production** (Doc) | Keyword only | 24 h | source, author, title, url, publishedAt | Dev/testing only | 1 month |
| Tiingo news | Free plan lists news history "N/A"; Power ($30) and Commercial ($50) get 3 months (Doc) | Good: tags by company, product, slang mentions (Doc) | "Real-time" (Doc) | publishedDate, crawlDate, tickers, tags, source | Internal use | Not usable on free |
| Benzinga | No free tier found. Account + key via licensing; contact sales (Doc). Via Massive it is a $99/month add-on (Doc) | Excellent | Fastest of the paid wires | Full | Paid | n/a |
| PR Newswire RSS | Free public RSS: all releases + ~17 industry categories (Doc) | **No company or ticker feeds** (Doc) | Real time | title, link, pubDate | Public RSS | Last N items |
| Business Wire feeds | Positioned as licensed feeds for media partners; free status unclear (Doc) | 250+ subject/industry keywords, no company feeds listed | Real time | Headlines | Licensing | n/a |
| GlobeNewswire | Public RSS by subject/org exists (3P) | Org feeds exist but our 5 companies do not use it as primary wire (Verify) | Real time | title, link, pubDate | Public RSS | Last N items |

### 2.2 Notes per source that change design decisions

**Finnhub.** The workhorse. One call per ticker per poll, with `from`/`to` as dates (not times), so each poll returns the whole day and we dedupe on `id`. Budget is shared with any Finnhub price calls (see research 01), so the news poller must go through one shared rate limiter. The `source` field is the publisher label Finnhub assigns (examples seen in the wild: "Yahoo", "MarketWatch", "SeekingAlpha", "Reuters"); "Yahoo" often hides the real originator, which matters for outlet counting (section 6).

**SEC EDGAR.** Best signal-to-noise source for D-07 event types and it is free forever. Two ways to poll:
- Global "latest filings" Atom, one call covers all companies: `https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb=&owner=include&start=0&count=100&output=atom`, filter locally by our five CIKs. Same with `type=4` for insider trades.
- Per-company JSON: `https://data.sec.gov/submissions/CIK##########.json` (10-digit zero-padded). Gives `acceptanceDateTime` and 8-K `items` codes, which map directly to event types: 1.01 material agreement, 2.02 results (earnings), 5.02 director/officer departure, 8.01 other events, 1.05 cybersecurity incident.
- CIKs: NVDA 0001045810, AAPL 0000320193, MSFT 0000789019, GOOGL 0001652044, AMZN 0001018724.
- Required header: `User-Agent: NewsEngine <email>` with Danny's email from `.env` (not hardcoded). Also `Accept-Encoding: gzip, deflate`.
- Form 4 for these five is mostly routine 10b5-1 selling. Treat as low weight unless the size or the insider (CEO) is unusual.

**Company newsroom / IR feeds.** Earnings releases appear here and on the 8-K within minutes of each other; whichever lands first wins. Confirmed tonight:
- NVDA: `https://nvidianews.nvidia.com/cats/press_release.xml` and SEC filings `https://investor.nvidia.com/rss/SECFiling.aspx?Exchange=CIK&Symbol=0001045810` (Doc)
- AMZN: `https://press.aboutamazon.com/.rss` (valid RSS 2.0, items dated 16 Dec 2026) (Doc)
- AAPL: Apple Newsroom RSS (`https://www.apple.com/newsroom/rss-feed.rss`) (Verify)
- MSFT: `https://news.microsoft.com/feed/` (Verify)
- GOOGL: Alphabet IR (abc.xyz) has no confirmed RSS; rely on 8-K item 2.02 plus Finnhub for GOOGL earnings (Verify)

**Massive.** Good metadata (multi-ticker tags, per-ticker sentiment with a reason), but the docs say news is updated hourly on every plan, so it cannot be the fast path. Great as failover and for backfill after downtime (D-10). 5 calls/min means one call per 12 s at most.

**Yahoo RSS.** Fast and keyless, but unofficial and Yahoo already killed its general feeds in Oct 2026. Use it, but behind a health check, and never as the only live source.

**Marketaux and Alpha Vantage.** 25 calls/day each is far too little for polling five tickers. Keep them for on-demand enrichment: when an event candidate fires, one call returns sentiment per ticker and (Marketaux) a `similar[]` cluster that directly helps outlet counting.

**GDELT and Google News RSS.** Neither has tickers; both are best at the "how many outlets picked this up" question. Query with company name plus event keywords, e.g. `"Nvidia" (export OR ban OR probe)` and `when:1h`.

**Rejected.** NewsAPI free is dev-only with a 24 h delay, which violates both ToS and the latency goal. Tiingo news is not on the free plan. Benzinga has no free path (only via paid Massive add-on). PR Newswire and Business Wire offer category firehoses only; our five companies use their own newsrooms and the 8-K, which we already cover.

## 3. Ticker tagging quality (ranked)

| Rank | Source | Precision for "this is about NVDA" | How to filter |
|---|---|---|---|
| 1 | SEC EDGAR, company IR RSS | Exact | None needed |
| 2 | Alpha Vantage | High, with per-ticker `relevance_score` | Keep `relevance_score >= 0.3` (tune in replay, D-14) |
| 3 | Marketaux | High, entity `match_score` + highlights | Keep top `match_score` entity |
| 4 | Massive | Medium-high, `tickers[]` list per article | Down-weight when `tickers[]` has more than 3 symbols (roundup article) |
| 5 | Finnhub company-news | Medium: includes roundups and "stocks to watch" | Headline must contain company name or ticker, else low weight |
| 6 | Yahoo per-ticker RSS | Medium | Same headline rule |
| 7 | Google News, GDELT | Low (keyword): "Apple" and "Amazon" collide with fruit and rainforest | Query `"Apple Inc" OR AAPL`, `"Amazon.com" OR AMZN OR AWS`; use only for counting, never as the trigger |

## 4. Field availability (for the normalised NewsItem model)

| Field | Finnhub | Massive | AV | Marketaux | Yahoo RSS | Google RSS | GDELT | EDGAR | IR RSS |
|---|---|---|---|---|---|---|---|---|---|
| headline | yes | yes | yes | yes | yes | yes | yes | form + company | yes |
| publisher / outlet | `source` (label) | `publisher.name` + homepage | `source` + `source_domain` | `source` (domain) | no (derive from link) | `source` + href | `domain` | "SEC" | company |
| url | yes (often a Finnhub redirect) | yes | yes | yes | yes | Google redirect | yes | yes | yes |
| published time | unix seconds | RFC3339 UTC | `YYYYMMDDTHHMMSS` | ISO UTC | RFC822 | RFC822 | `seendate` (crawl time) | `acceptanceDateTime` | RFC822 |
| tickers | queried symbol only | list | list + relevance | entities + match score | queried symbols | none | none | CIK | implicit |
| sentiment | no (premium) | per-ticker label + reason | overall + per-ticker | per-entity score | no | no | tone (via other modes) | no | no |
| summary | yes | `description` | `summary` | `snippet` | `description` | no | no | 8-K items | `description` |

Design implication: the normalised model needs `outlet_key` (derived), `published_at` (UTC), `first_seen_at` (our clock, for latency stats), `tickers[]`, `ticker_relevance`, `sentiment` (nullable), `source_api`, and `is_primary_source` (EDGAR / IR / wire).

## 5. Polling schedule and call budget (5 tickers)

Session windows in US Eastern time: **active** = 04:00 to 20:00 ET (pre-market, regular, after-hours, per D-16) = 16 h; **quiet** = 20:00 to 04:00 ET = 8 h. Weekends: quiet cadence all day.

| Source | Active cadence | Quiet cadence | Calls/day (weekday) | Peak calls/min | Limit | Headroom |
|---|---|---|---|---|---|---|
| Finnhub company-news (5 tickers) | each ticker every 2 min | every 15 min | 5 x 480 + 5 x 32 = **2,560** | 2.5 | 60/min | ~96% free, leaves room for price calls |
| Finnhub market news (`general` + `merger`, `minId`) | every 5 min | every 30 min | 2 x (192 + 16) = **416** | 0.4 | shared 60/min | fine |
| SEC getcurrent Atom (8-K and 4) | every 1 min during 06:00 to 22:00 ET filing window (16 h) | every 30 min | 2 x (960 + 16) = **1,952** | 2 | 10/s | trivial |
| SEC submissions JSON (5 CIKs, reconciliation / backfill) | every 30 min | every 2 h | 5 x (32 + 4) = **180** | burst 5 | 10/s | trivial |
| Company IR RSS (4 confirmed feeds + NVDA SEC feed) | every 3 min | every 30 min | 5 x (320 + 16) = **1,680** | 1.7 | polite | fine |
| Massive news (5 tickers) | each ticker every 15 min (data is hourly) | every 60 min | 5 x (64 + 8) = **360** | burst 5, spread 1 per 12 s | 5/min | fine if spread |
| Yahoo RSS (per ticker) | every 5 min | every 30 min | 5 x (192 + 16) = **1,040** | 1 | unknown | keep jitter |
| Marketaux | on demand only, max 20/day; 5 reserved for digest backfill | none | **<= 25** | n/a | 25/day | hard cap in code |
| Alpha Vantage | on demand only (one ticker per call) | none | **<= 20** (reserve 5 for price failover if research 01 uses AV) | n/a | 25/day | hard cap in code |
| GDELT | on demand: 1 per candidate event, plus 1 re-check 15 min later | none | **~20 to 60** | <= 12/min (1 per 5 s) | 1 per 5 s | serialise |
| Google News RSS | on demand: 1 per candidate event, plus 1 re-check | none | **~20 to 60** | <= 1/min | unknown | jitter, back off 1 h on 429/CAPTCHA |
| **Total** | | | **~6,900 to 7,000 scheduled + ~100 on demand** | **~6 to 8** | | |

Rules for the poller:
- One token bucket per provider, shared between news and price jobs for the same provider (Finnhub, AV, Massive).
- Add 0 to 20 % random jitter to every interval; never poll on exact minute boundaries.
- On 429 or 5xx: exponential back-off, mark source degraded, and promote the next source for that role (D-05). Health state goes into the cached "last known state" so the API never shows a blank (D-02).
- Earnings days: tighten Finnhub and IR RSS to every 1 min from 15:55 to 17:00 ET for the ticker reporting (adds ~65 Finnhub calls; still within budget). Earnings dates come from Finnhub's free earnings calendar (Verify in research 01/03).
- Quiet hours (D-17) affect alerting only, not polling: keep collecting so the digest (D-10) is complete.

## 6. Counting "number of distinct outlets" for a story (D-07)

### 6.1 What each source can tell us

| Source | Outlet identity available | Gotchas |
|---|---|---|
| Finnhub | `source` label | "Yahoo" is an aggregator label that hides Reuters/AP/Motley Fool originators; URL is sometimes a Finnhub redirect |
| Massive | `publisher.name`, `publisher.homepage_url` | Publisher set is small (mostly Benzinga, Zacks, Motley Fool, GlobeNewswire, Investing.com; Verify), so counts skew low |
| Alpha Vantage | `source`, `source_domain` | Clean |
| Marketaux | `source` (domain) and `similar[]` (already-clustered near-duplicates, each with its own source) | Only 3 articles per call on free, but `similar[]` can hold more |
| GDELT | `domain` per article; 250 records per call | Broad web coverage (thousands of domains) incl. low-quality sites |
| Google News RSS | `source.title` + `source.href` | Link is a Google redirect; use `source.href` for identity |
| Yahoo RSS | none; must derive from link (often finance.yahoo.com) | Weakest; do not use for counting |
| EDGAR / IR RSS | primary source | Not an "outlet"; marks the story as confirmed |

### 6.2 Method

1. **Cluster into stories.** Same ticker, published within a 6 h window, and headline similarity above a threshold (embedding cosine via MongoDB vector search, D-11; fallback: token-set ratio >= 0.6 on normalised headline). Seed clusters from primary sources (8-K, IR release) when present.
2. **Derive `outlet_key`** per article, in order of preference: `source_domain` / publisher homepage / `source.href` registrable domain (e.g. `reuters.com`); else the provider's source label mapped through an alias table (`"Reuters"` -> `reuters.com`, `"MarketWatch"` -> `marketwatch.com`). Strip `www.`, `finance.`, `amp.`.
3. **Exclude non-independent outlets.** Do not count aggregators (`yahoo.com`, `finnhub.io`, `news.google.com`, `msn.com`) unless they are the original author; do not count wire distribution (`prnewswire.com`, `businesswire.com`, `globenewswire.com`) or the company's own site as an outlet: those set `is_primary_source` instead.
4. **Deduplicate across APIs.** The same article can arrive from Finnhub, Massive and Yahoo; dedupe on canonical URL (strip query/tracking params) then on `(outlet_key, normalised headline)`.
5. **Count with time.** Report `outlets_15m`, `outlets_60m` measured from the cluster's earliest `published_at`. D-07 cares about how many pick it up *quickly*, so the 15 to 60 minute count is the signal, not the all-day total.
6. **Enrich on demand.** When a cluster crosses the "heavy news type" bar or an early 1.5 % move (D-08), spend one GDELT call (`domain` list) and one Google News RSS call (`when:1h`) to widen the count beyond our polled sources. Union their `outlet_key`s into the cluster.
7. **Weight outlets (later, optional).** A tier list (Reuters, Bloomberg, WSJ, FT, CNBC, AP = tier 1) lets "3 tier-1 outlets in 30 min" outrank "10 content farms". Keep the raw distinct count as well for transparency.

## 7. Open questions for the builder / later research

- Measure real latency per source during the recorded days (D-14): store `published_at` and `first_seen_at` for every item, then report median lag per source. Tonight's latency figures are from docs and third parties only.
- Confirm Finnhub free tier's 60/min with a live key and check the `X-Ratelimit-Remaining` header.
- Confirm Apple, Microsoft, Alphabet feed URLs (marked Verify).
- Confirm Marketaux free quota (pricing page said 25/day in Dec 2026; older sources say 100/day).
- Check whether Finnhub returns Benzinga/Reuters items or only aggregated ones; affects outlet counting.

## 8. Pages that could not be read tonight

| URL | Reason | Workaround used |
|---|---|---|
| https://finnhub.io/docs/api/company-news | Fetch blocked (permission timed out) | Finnhub OpenAPI spec mirrored in `finnhub-ts` on unpkg |
| https://finnhub.io/docs/api/rate-limit | Fetch blocked | Same spec + finnhub-js GitHub issue |
| https://finnhub.io/docs/api/market-news | Fetch blocked | Same spec |
| https://www.tiingo.com/documentation/news | Fetch blocked | Tiingo product page |
| https://www.finnhub.io/docs/api | Page is JavaScript-rendered; no content | Spec mirror |
| https://alphavantage.co/documentation | News section beyond readable length | Mirror of AV docs (jsDelivr) |

## 9. Sources

- Finnhub pricing: https://finnhub.io/pricing
- Finnhub OpenAPI spec (mirror): https://unpkg.com/finnhub-ts@1.0.7/swagger.json
- Finnhub free tier 60/min discussion: https://github.com/Finnhub-Stock-API/finnhub-js/issues/2
- Finnhub client rate limiter (30/s): https://docs.rs/crate/finnhub/0.2.2/source/src/rate_limiter.rs
- Massive news endpoint: https://massive.com/docs/rest/stocks/news
- Massive stocks plans: https://massive.com/stocks and https://massive.com/pricing
- Marketaux pricing: https://www.marketaux.com/pricing
- Marketaux docs: https://www.marketaux.com/documentation
- Alpha Vantage free key limits: https://www.alphavantage.co/support/
- Alpha Vantage docs: https://alphavantage.co/documentation (mirror: https://cdn.jsdelivr.net/npm/@saibolla/ada@0.1.3/skills/alpha-vantage/references/intelligence.md)
- Tiingo news product: https://www.tiingo.com/products/news-api
- NewsAPI pricing: https://newsapi.org/pricing
- Benzinga docs: https://docs.benzinga.com/introduction/welcome.md
- SEC accessing EDGAR data: https://www.sec.gov/os/accessing-edgar-data
- SEC developer resources: https://www.sec.gov/developer
- SEC EDGAR RSS patterns: https://feeder.co/knowledge-base/rss-feed-creation/sec-edgar-rss-feeds/
- edgartools SEC compliance: https://edgartools.readthedocs.io/en/stable/resources/sec-compliance/
- edgartools current filings: https://edgartools.readthedocs.io/en/latest/guides/current-filings/
- GDELT DOC 2.0 API: https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
- GDELT data sources overview: https://rbozydar.github.io/py-gdelt/getting-started/data-sources
- GDELT rate limit test and terms: https://apiserpent.com/blog/gdelt-vs-google-news-api
- Google News RSS parameters: https://newscatcherapi.com/blog/google-news-rss-search-parameters-the-missing-documentaiton
- Yahoo Finance RSS status: https://feeder.co/knowledge-base/rss-content/yahoo-news-rss-feeds/
- PR Newswire RSS: https://prnewswire.com/rss/
- Business Wire feed options: https://businesswire.com/help/feed-options
- NVIDIA IR RSS: https://investor.nvidia.com/investor-resources/rss/default.aspx
- Amazon press RSS: https://press.aboutamazon.com/.rss
