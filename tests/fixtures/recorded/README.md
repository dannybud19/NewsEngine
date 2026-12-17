# Recorded provider fixtures

Every file under this folder is **synthetic**: hand-written from the documented response
shapes (research 01 and 02, provider docs) because the cloud build box cannot reach the
providers (D-23). Field names, nesting and formats follow the docs; the values are made up.

Replace them with real, scrubbed recordings once the engine has run live (hardening step 3).
The recorder already strips keys and the `SEC_USER_AGENT` header (O-45); still look at each
file by hand before committing it.

| Folder | Provider | Shape source |
|---|---|---|
| `finnhub_news/` | Finnhub `/company-news`, `/news?category=` | list of `{category, datetime, headline, id, image, related, source, summary, url}` |
| `edgar/` | SEC getcurrent Atom, `data.sec.gov/submissions/CIK##########.json` | Atom entries `"<form> - <NAME> (<CIK>) (<role>)"`; `filings.recent` column arrays |
| `ir_rss/` | Company newsroom RSS 2.0 (NVIDIA, Amazon) | `title, link, pubDate, description, guid` |
| `massive_news/` | Massive (Polygon) `/v2/reference/news` | `{results: [{id, publisher{name, homepage_url}, title, published_utc, article_url, tickers, description}]}` |
| `yahoo_rss/` | Yahoo Finance `rss/2.0/headline?s=` | RSS 2.0 items, no publisher field |
| `google_news/` | Google News RSS search | RSS 2.0 items with `<source url="...">Publisher</source>` |
