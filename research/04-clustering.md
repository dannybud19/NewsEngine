# Research 04: story clustering and dedupe

Status: research note, 17 Dec 2026. Feeds Phase 2 (architecture). Relevant decisions: D-01, D-02, D-05, D-07, D-11, D-12, D-14, D-23.

## 1. TL;DR (recommendation)

| Question | Recommendation |
|---|---|
| Pipeline | 3 layers, cheapest first: (1) exact dedupe by canonical URL / feed GUID / normalised title, (2) near-duplicate "syndicated copy" check with word-shingle Jaccard, (3) semantic event clustering with sentence embeddings, scoped per ticker and per time window, with hard "do not merge" guards |
| Clustering algorithm | Online single-pass "nearest event" (leader-follower / First Story Detection style). No batch re-clustering, no DBSCAN/HDBSCAN |
| Scope | Per ticker. An article about AAPL and MSFT is clustered once in each ticker's space |
| Time window | Match against events active in the last 24h (last activity), event max lifespan 72h |
| Local embedding model | `sentence-transformers/all-MiniLM-L6-v2` (22.7M params, 384 dims, Apache-2.0). Light alternative: `minishlab/potion-base-8M` (model2vec, no PyTorch) |
| API embeddings | Not for MVP. voyage-4-lite is effectively free at our volume but adds a network dependency (D-02, D-05). Keep as a config option |
| Vector search | Do the similarity search in-process (numpy brute force over the active window). Atlas `$vectorSearch` is optional, only for digest / history lookups. Same code path offline (D-23) |
| Default thresholds (MiniLM-L6) | cosine >= 0.80 merge; 0.62 to 0.80 merge only if corroborated (same event type or shared salient token); < 0.62 new event. Starting values, calibrate on replayed days (D-14) |
| MinHash / SimHash | Not needed at our scale (hundreds of articles a day for 5 tickers). Exact Jaccard on sets is fast enough. Keep LSH as a note for later |
| Outlet counting | Count distinct *original publishers*, not feeds or aggregator domains. Syndicated copies and press-release wires do not add outlets |
| Build box | Hugging Face model downloads are blocked from the build box (checked: `huggingface.co` returns proxy 403; PyPI works). Ship a pure-numpy `HashingEmbedder` for tests and the fallback path; real models are optional extras |

## 2. Evidence: why three layers, and why lexical similarity is not enough

### 2.1 What the literature and industry do

| Source | What they do | Numbers |
|---|---|---|
| Feedly engineering | LSH near-dup first, then clusters new articles against the last week (data stream clustering). A near-dup of an article already in a story joins that story immediately | dup threshold "more than 80% similar"; about 80% of articles are duplicates, so only 1 in 5 needs the full clustering step. https://feedly.com/engineering/posts/reducing-clustering-latency |
| NewsCatcher API | Embedding cosine > 0.95 flags duplicates, then Levenshtein recheck (title 0.97, content 0.92); one parent per group chosen by credibility and timestamp; compare against the past 7 days | https://www.newscatcherapi.com/docs/news-api/guides-and-concepts/articles-deduplication.md |
| Distill Intelligence (company news API) | Scope by entity first (company domain), then cosine against active clusters in a rolling window; later articles appended to a `sources` array; separate same-day developments must stay distinct; tier-one or company source preferred as headline over syndicated wire copies | coverage of one event typically breaks within 18 to 72h. https://www.distillintelligence.com/blog/automated-story-clustering-and-deduplication-in-company-news-apis |
| Commetric (news near-dup) | MinHash LSH (datasketch) with word trigram shingles | Jaccard >= 0.8; estimates 30 to 40% of news stories are reprints. https://medium.com/commetric/detecting-near-duplicates-in-the-news-3a276554f2a7 |
| Silcock et al. 2022, Noise-Robust De-Duplication at Scale | Compared hashing vs neural on 27k labelled news articles | ARI: MinHash LSH 73.7, word N-gram overlap 75.0, fine-tuned bi-encoder 91.5, bi-encoder + cross-encoder 93.7; off-the-shelf S-BERT about 70. Neural found about 10x more duplicates than hashing. https://arxiv.org/pdf/2210.04261 |
| Incremental clustering baseline for event detection (2024) | Mini-batch First Story Detection: each item joins its nearest neighbour's cluster within the last w items if cosine distance < t, else starts a new cluster. O(n*w) | t = 0.5 distance (all-mpnet-base-v2), t = 0.55 works across several SBERT models; beats far heavier methods (72 s vs 5+ days). https://arxiv.org/pdf/2412.15257 |
| AWS FSI news clustering | Incremental DBSCAN with centroids kept in memory; batch DBSCAN over a growing pool became too slow (3+ min at 110k) | https://aws.amazon.com/blogs/industries/near-real-time-news-clustering-and-summarization-for-fsi |
| Manku et al. 2007 (Google crawler) | Charikar simhash for web-scale near-dups | 64-bit fingerprints, Hamming distance <= 3, for 8B pages. https://archives.iw3c2.org/www2007/paper215.php.html |
| Alonso et al. 2013, Duplicate News Story Detection Revisited | Syndicated news differs mostly in headlines, captions, templates, local additions; TF-IDF weighted shingles beat prior methods | https://www.microsoft.com/en-us/research/?p=164836 |

Takeaways:
1. Everyone does a cheap duplicate pass first, then a semantic pass on the rest.
2. Online "join nearest cluster or start a new one" is the standard for streams; batch clustering is too slow and unstable for live alerts.
3. Scoping by entity and a time window is what prevents most false merges.
4. Hashing alone misses paraphrased coverage (ARI ~74 vs ~92 for neural).

### 2.2 Our own quick test (headlines only, this box, 17 Dec 2026)

12 hand-written headline pairs in our domain, scored with word Jaccard, word TF-IDF cosine (1 to 2 grams), char TF-IDF cosine (3 to 5 grams) and MinHash on word bigrams. M = same story, N = different story.

| Label | Pair | Word Jaccard | Char cosine |
|---|---|---|---|
| M | "Nvidia beats estimates as data center revenue jumps 94%" / "NVIDIA Q3 earnings top Wall Street forecasts on AI chip demand" | 0.05 | 0.08 |
| M | "Apple to pay $490 million to settle shareholder lawsuit over China sales" / "Apple agrees to $490M settlement in investor suit tied to iPhone demand in China" | 0.15 | 0.28 |
| M | "Microsoft CEO Satya Nadella to step down" / "Satya Nadella stepping down as Microsoft chief executive" | 0.31 | 0.54 |
| M | "EXCLUSIVE: Amazon in talks to acquire Peloton" / "Amazon is in talks to buy Peloton, sources say" | 0.45 | 0.49 |
| M | "Alphabet shares fall after DOJ wins Chrome divestiture ruling" / "Google ordered to sell Chrome in antitrust case; Alphabet stock drops" | 0.11 | 0.22 |
| M | same Nvidia headline with and without "(Reuters)" | 0.90 | 0.88 |
| N | "Microsoft to buy gaming studio for $2 billion" / "Microsoft to cut 2,000 jobs in gaming division" | 0.31 | 0.41 |
| N | "Nvidia stock rises 3% in premarket trading" / "Nvidia stock falls 3% in premarket trading" | 0.75 | 0.82 |
| N | "Alphabet Q3 earnings beat estimates" / "Alphabet Q2 earnings beat estimates" | 0.67 | 0.94 |

Result: lexical scores for real paraphrases (0.05 to 0.54) overlap fully with different stories (0.07 to 0.94). No lexical threshold separates them. So:
- Lexical similarity is only safe for the narrow "syndicated copy" job (very high overlap) and even then needs a number/direction guard (the Q2 vs Q3 pair scores 0.94 char cosine).
- Paraphrase merging needs embeddings, or, when no model is available, the event-type rule in section 5.4.
- Guards for numbers, quarters and direction are required regardless of the similarity method.

## 3. Layer 1: exact dedupe

### 3.1 URL canonicalisation

Apply in order, then `url_key = sha1(canonical_url)`:

1. Resolve known redirect wrappers when the feed gives the target (Google News `news.google.com/rss/articles/...`, `finance.yahoo.com/m/...` short links, `feedproxy`). If the target cannot be resolved without a network call, do not resolve; rely on GUID and title keys instead.
2. Prefer the publisher canonical URL when the feed provides it (`link rel=canonical`, `og:url`, API `url` field over `source_url`).
3. Lowercase scheme and host; drop `www.`, `m.`, `amp.` host prefixes; force `https`.
4. Drop fragment (`#...`).
5. Drop tracking query params: `utm_*`, `fbclid`, `gclid`, `dclid`, `msclkid`, `mc_cid`, `mc_eid`, `guccounter`, `guce_referrer`, `guce_referrer_sig`, `.tsrc`, `ncid`, `cmpid`, `cmp`, `ref`, `ref_src`, `src`, `soc_src`, `soc_trk`, `yptr`, `taid`, `smid`, `sr_share`, `ito`, `__twitter_impression`, `ocid`, `partner`, `siteid`, `feedName`, `feedType`, `rss`. Keep the list in config.
6. Drop AMP path forms: trailing `/amp`, `/amp/`, `?amp`, `outputType=amp`.
7. Sort the remaining query params; remove empty ones; remove trailing slash from the path; percent-decode unreserved characters.

Standard library `urllib.parse` is enough; no dependency needed. Reference lists of tracking params: https://doc.wikimedia.org/pywikibot/stable/_modules/scripts/tracking_param_remover.html and https://docs.rs/crate/tracking-params/0.1.6/source/src/rules.rs

### 3.2 Other exact keys

| Key | Purpose |
|---|---|
| `(provider, provider_article_id)` | Finnhub / Alpaca / Polygon / RSS `guid`. Same item seen again on the next poll |
| `url_key` | Same article reached via two feeds |
| `title_key = sha1(outlet + "|" + normalised_title + "|" + date)` | Same outlet republishing under a new URL (common for Yahoo, MarketWatch live pages) |

Title normalisation for keys and for all similarity steps: lowercase, NFKC, strip outlet suffixes (" - Yahoo Finance", " | Reuters"), strip Reuters/AP style prefixes (`UPDATE 1-`, `UPDATE 2-`, `CORRECTED-`, `REFILE-`, `EXCLUSIVE-`, `BREAKINGVIEWS-`, `WRAPUP 1-`, `BRIEF-`), strip `(Reuters) -`, `(AP) -` datelines, strip ticker tags like `(NASDAQ:NVDA)` and `$NVDA`, collapse whitespace. Store the stripped prefixes as flags (`is_update`, `is_correction`, `is_exclusive`) because they matter in section 7.

An exact hit never creates a new article; it updates `last_seen` and, if the title or body changed, stores a new version (section 7).

## 4. Layer 2: syndicated copy detection (lexical near-duplicate)

Goal: catch wire copies reprinted by other sites (Reuters on Yahoo, AP on 100 local sites, Benzinga content on many aggregators) cheaply and with near-zero false positives.

- Shingles: word 3-grams of normalised title + first 400 chars of summary/body (if available), else word 2-grams of the title alone.
- Score: exact Jaccard on Python sets. At our volume (hundreds of items a day across 5 tickers, a window of tens to a few hundred per ticker) brute force costs microseconds per comparison, so MinHash LSH and SimHash add complexity for no gain. If volume ever grows 100x, swap in `datasketch.MinHashLSH` (threshold 0.8, 128 permutations); the interface stays the same.
- Rule: `jaccard >= 0.80` AND no hard conflict (section 6) -> syndicated copy of that article. Threshold 0.8 matches Commetric and Feedly.
- Effect: the copy joins the same event; it is recorded as a member but flagged `syndicated_of = <article_id>`; it does not add a new independent outlet unless its outlet is the original publisher of the wire story (section 8).

## 5. Layer 3: semantic event clustering

### 5.1 Embedding model choice

| Option | Size | Quality signal | CPU cost | Deps | Verdict |
|---|---|---|---|---|---|
| `all-MiniLM-L6-v2` | 22.7M params, 384 dims, about 90 MB on disk; trained on 1.17B sentence pairs; Apache-2.0 | MTEB avg 55.93 (as reported on the potion card) | One blog measured about 34 ms per sentence on CPU with PyTorch at batch size 1 and about 16 ms with ONNX Runtime (CPU unnamed). Batched it is much faster. At our volume (< 2,000 headlines a day) this is negligible either way | `sentence-transformers` + PyTorch CPU (heavy install, ~hundreds of MB) | Default. Standard, well understood, good on short text |
| `potion-base-8M` (model2vec static embeddings) | 7.56M params; MIT | MTEB avg 51.08, about 92% of MiniLM-L6 | "Orders of magnitude faster" than transformers on CPU (model card, qualitative) | `model2vec` (no PyTorch) | Light option for laptop or Docker; weaker on word order, so the guards in section 6 matter more. Needs its own thresholds |
| `all-mpnet-base-v2` | 110M params, 768 dims | Best of the `all-*` family; about 5x slower than MiniLM-L6 (sbert.net) | Higher | sentence-transformers | Not worth it for headlines |
| voyage-4-lite (API) | n/a | Strong general model | Network call | HTTP | $0.02 per 1M tokens, first 200M tokens free per account. Our volume is about 50k tokens a day, so free for decades. Rejected for MVP only because it adds a second external dependency to a path that must work offline (D-02, D-05). Config option |
| Atlas Automated Embedding (Voyage inside Atlas, works on M0) | n/a | voyage-4 family | Done by Atlas at index time | Atlas | Rejected for MVP: embeddings only exist when Atlas is reachable, so the in-memory fallback could not cluster |

Sources: https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2 , https://huggingface.co/minishlab/potion-base-8M , https://sbert.net/docs/sentence_transformer/pretrained_models.html , https://docs.voyageai.com/docs/pricing , https://docs.voyageai.com/docs/rate-limits , https://www.mongodb.com/docs/vector-search/crud-embeddings/automated-embedding/models.md , https://towardsai.com/p/machine-learning/unleashing-the-power-of-onnx-for-speedier-sbert-inference

Laptop lightness:
- Lazy-load the model on first use; encode in one batch per poll cycle.
- Cache embeddings by `sha1(normalised_text)` so re-polled items are never re-encoded.
- Optional `backend="onnx"` in sentence-transformers. sbert.net recommends `openvino-qint8` (small accuracy loss) or `onnx` for CPU and says to benchmark on your own hardware: https://sbert.net/docs/sentence_transformer/usage/efficiency.html
- In Docker, download the model at image build time so runtime needs no Hugging Face access.

Text to embed: `normalised_title + ". " + first 300 chars of summary` (summary if the feed has one, title only otherwise). Headlines carry most of the signal; long bodies add noise and cost.

### 5.2 Embedder interface (so the build box works)

```
class Embedder(Protocol):
    name: str          # used to pick thresholds from config
    dim: int
    def encode(self, texts: list[str]) -> np.ndarray   # L2-normalised rows

MiniLMEmbedder      # optional extra: sentence-transformers
Model2VecEmbedder   # optional extra: model2vec
HashingEmbedder     # pure numpy, deterministic: hashed word 1-2 grams + char 3-5 grams, TF weights, L2 norm
FixtureEmbedder     # tests: returns stored vectors from a JSON fixture keyed by text hash
```

`HashingEmbedder` is lexical, so it cannot merge paraphrases (section 2.2). When it is active the engine runs in "lexical mode": Layer 2 plus the event-type rule in 5.4. This is degraded but safe (it splits rather than false-merges). Log which mode is active.

### 5.3 Thresholds (per embedder, in config)

| Embedder | `t_high` (merge) | `t_low` (merge if corroborated) | Below `t_low` |
|---|---|---|---|
| all-MiniLM-L6-v2 | 0.80 | 0.62 | new event |
| potion-base-8M | 0.85 | 0.70 | new event (calibrate before use) |
| HashingEmbedder | n/a (lexical mode) | n/a | n/a |

Basis: published FSD work clusters same-event items at cosine similarity above about 0.45 to 0.5 (distance t = 0.5 to 0.55) with mpnet, which is an event-level (loose) bar for tweets; NewsCatcher uses 0.95 for strict duplicates. Same-event headline paraphrases sit between those. The values above are deliberately on the strict side because a false merge can hide a second important story ("never miss what matters"), while a false split only costs a duplicate alert, which the notifier can collapse. They are starting points: the planner should include a calibration task that labels about 200 pairs from replayed days (D-14) and picks the lowest `t_high` with precision >= 0.97 and the lowest `t_low` with precision >= 0.95 when corroborated.

"Corroborated" means at least one of:
- same non-generic `event_type` (from the cause classifier, D-07), or
- a shared salient token that is not the company name or ticker: a person name, product, counterparty, or a matching money amount (within 5%).

### 5.4 Event-type rule (works with or without embeddings)

Some event types are "one per company per day" in practice: `earnings`, `guidance`, `ceo_exit`, `cfo_exit`, `acquisition_target`, `acquirer_deal` (with counterparty), `regulatory_ban`, `index_change`, `dividend_change`, `buyback`, `stock_split`. For these: same ticker + same event_type + within 24h + no hard conflict (section 6) -> merge, even with low text similarity. This rule alone handles the hardest paraphrase pair in section 2.2 (NVDA earnings, char cosine 0.08). For `acquirer_deal` require the same counterparty token. For generic types (`other`, `analyst_rating`, `price_move`, `product`, `legal`) the rule does not apply; similarity decides.

If no event type is available (classifier not built yet), skip this rule.

## 6. Hard guards: "same company, different story"

Any guard firing blocks a merge at Layers 2 and 3 regardless of score:

| Guard | Rule | Example blocked |
|---|---|---|
| Event type conflict | Both have non-generic event types and they differ | "Nvidia beats estimates" (earnings) vs "Nvidia CFO resigns" (exec exit) |
| Fiscal period conflict | Both mention a quarter / fiscal year and the sets are disjoint | "Alphabet Q3 earnings" vs "Alphabet Q2 earnings" |
| Money conflict | Both contain money amounts and no pair is within 5% (normalise $490M = $490 million = 0.49B) | "Microsoft to buy studio for $2 billion" vs "Microsoft settles for $20 million" |
| Direction conflict | Both are price-move style (contain rise/fall words) and directions are opposite | "Nvidia stock rises 3%" vs "Nvidia stock falls 3%" |
| Counterparty conflict | Both name a deal counterparty and they differ | "Amazon in talks to buy Peloton" vs "Amazon in talks to buy iRobot" |
| Roundup | Article tagged with >= 3 watched tickers or matches roundup patterns ("stocks to watch", "Magnificent Seven", "market wrap", "biggest movers") | Roundups go to a per-day `roundup` bucket; they never seed or join single-company events and never count as outlets |

Percentages are not a conflict on their own: outlets report "up 3%" and "up 4%" at different times for the same move.

Anti-chaining: an article joins an event only if its best member similarity >= threshold AND its similarity to the event centroid >= `t_low - 0.10`. This stops A~B~C chains drifting into a different story (single-link chaining is the classic false-merge cause).

Lifespan cap: an event accepts new members only while `now - last_seen <= 24h` and `now - first_seen <= 72h`. A genuinely new development days later becomes a new event, linked with `follows = <old_event_id>` if it would have matched.

## 7. Updates, corrections and late arrivals

| Case | Detection | Action |
|---|---|---|
| Same article re-polled, unchanged | exact key hit | update `last_seen` only |
| Same URL/GUID, changed title or body | exact key hit + content hash differs | store a new `version`; re-embed; keep event membership (do not move it); if the new version trips a hard guard against its event, flag `needs_review` and log |
| Wire update (`UPDATE 2-`, `WRAPUP`) under a new URL | prefix flag + Layer 2/3 match | join the same event; mark `is_update`; it can raise the event's severity (e.g. new facts) but does not add an outlet if same publisher |
| Correction (`CORRECTED-`, "Correction:" in body) | prefix/body flag | join the event; set `event.corrected = true`; if the event already alerted, emit an `event_updated` message (goes to the digest in quiet hours, D-17) and allow one re-summarise (D-13 budget); never a second interrupt unless severity increased |
| Late syndicated copy after the event closed | Layer 2 match against closed events (look back 72h) | attach as member and count outlet; no re-alert |
| Follow-on story (next day, "extends gains after earnings") | semantic match but outside lifespan | new event with `follows` link |

## 8. Distinct outlet counting

- `outlet_id` = the original publisher, not the feed and not the aggregator host. Order of precedence: API `source`/`publisher` field, then RSS `<source>` element, then registered domain of the canonical URL (eTLD+1 via a bundled public suffix list snapshot so it works offline), then the aggregator domain as a last resort.
- Map aliases in config (`reuters.com`, `Reuters`, `reuters` -> `reuters`; `finance.yahoo.com` is an aggregator, not an outlet, when it carries a `provider`).
- Press-release wires (`prnewswire`, `businesswire`, `globenewswire`, `accesswire`, company IR sites) are `source_kind = company`. They are recorded and can confirm the event, but they do not count as independent coverage.
- Syndicated copies (Layer 2 `syndicated_of`) count as one outlet: the original publisher.
- Per event store: `outlets` (set), `independent_outlet_count`, `early_outlet_count` = distinct independent outlets with first article within 60 min of `first_seen` (the "picked up quickly" signal for D-07), and `has_company_source`.
- Use `published_at` from the source when present and sane (not in the future, not older than 72h on first sight), else `seen_at`.

## 9. Storage: Atlas and the in-memory fallback

### 9.1 Atlas Free (M0) facts that matter

| Limit | Value | Source |
|---|---|---|
| Storage | 0.5 GB including indexes | https://mongodb.com/docs/atlas/reference/free-shared-limitations/ |
| Throughput | 100 reads+writes per second, then throttled | same |
| Search + vector indexes | max 3 on Free (10 on Flex), any mix of `search` and `vector` | https://www.mongodb.com/docs/vector-search/deployment/compatibility-limitations.md |
| Vector dims | up to 8192 | same |
| Pre-quantised BinData vectors | supported (7.0.2+) | same |
| Data transfer | 10 GB in / 10 GB out per rolling 7 days | free-shared-limitations page |

Budget: 2,000 articles a day x 14 days of full detail (D-12) x 384 float32 stored as BinData (1.5 KB) is about 42 MB. Storing vectors as BSON double arrays costs roughly 3x more (each element has a type byte and a key string), so use BinData float32. Drop embeddings after the 2-week full-detail window (D-12); keep only event metadata and links.

### 9.2 Recommendation: in-process similarity, Atlas for persistence

The candidate set per new article is one ticker's active events from the last 24 to 72h: tens to low hundreds of vectors. A numpy matrix product over that is sub-millisecond. So:

- On startup, load active events (and their member vectors or centroids) for each ticker from the store with a normal indexed query `{ticker, last_seen >= now-72h}`.
- Do all matching in memory. Persist new articles and event changes to the store.
- This is identical for `MongoEventStore` and `InMemoryEventStore`, so the fallback is not a second algorithm, just a second store (D-23).
- Atlas `$vectorSearch` stays optional, for "find similar past events" in the digest or later features. If used, one `vector` index on `articles.embedding` with filter fields `tickers` and `published_at` (uses 1 of the 3 M0 index slots). For small filtered sets use `exact: true` (ENN). Proposed index:

```json
{
  "fields": [
    {"type": "vector", "path": "embedding", "numDimensions": 384, "similarity": "cosine"},
    {"type": "filter", "path": "tickers"},
    {"type": "filter", "path": "published_at"}
  ]
}
```

This is a small deviation from D-11 ("vector search for dedupe"): vector search is still used, but not on the hot path. Suggest the orchestrator logs it as an O-xx decision.

### 9.3 Collections

`articles`: `_id` (url_key), `provider_ids[]`, `canonical_url`, `outlet_id`, `source_kind` (news/company/aggregator), `title`, `title_norm`, `flags` (update/correction/exclusive), `summary`, `published_at`, `seen_at`, `tickers[]`, `event_ids{ticker: event_id}`, `syndicated_of`, `content_hash`, `versions[]`, `embedding` (BinData, optional), `embedder` (name). Unique index on `_id`; index on `(tickers, published_at)`.

`events`: `_id`, `ticker`, `event_type`, `status` (open/closed), `first_seen`, `last_seen`, `seed_article_id`, `headline_article_id`, `article_ids[]`, `centroid` (BinData), `n_members`, `outlets[]`, `independent_outlet_count`, `early_outlet_count`, `has_company_source`, `corrected`, `follows`, `alerted_at`. Index on `(ticker, last_seen)`.

Headline choice for an event: company source or tier-one outlet (Reuters, Bloomberg, WSJ, CNBC, AP, FT) first, then earliest; never a syndicated copy (Distill does the same).

## 10. The algorithm

### 10.1 Default parameters

```yaml
clustering:
  embedder: minilm            # minilm | potion | voyage | hashing
  embed_text_summary_chars: 300
  window_last_activity_h: 24
  event_max_lifespan_h: 72
  late_copy_lookback_h: 72
  syndicated_jaccard: 0.80
  shingle_n: 3                # 2 when only a title is available
  thresholds:
    minilm:  {t_high: 0.80, t_low: 0.62}
    potion:  {t_high: 0.85, t_low: 0.70}
  centroid_margin: 0.10       # centroid sim must be >= t_low - margin
  same_type_merge_window_h: 24
  money_tolerance: 0.05
  roundup_min_tickers: 3
  early_outlet_window_min: 60
```

### 10.2 Pseudocode

```
def ingest(batch):                         # one poll cycle, any number of feeds
    new = []
    for raw in batch:
        a = normalise(raw)                 # canonical URL, title_norm, flags, outlet_id, tickers
        hit = store.find_exact(a.provider_id, a.url_key, a.title_key)
        if hit:
            if hit.content_hash != a.content_hash:
                store.add_version(hit, a); reembed(hit)
                for ev in hit.events: recheck_guards(ev, hit)   # flag needs_review
                if a.flags.correction: mark_corrected(hit.events)
            else:
                store.touch(hit)
            continue
        new.append(a)

    vecs = embedder.encode([text_for(a) for a in new])          # one batch, cached by hash

    for a, v in zip(new, vecs):
        a.embedding = v
        store.insert_article(a)
        if is_roundup(a):
            attach_to_roundup_bucket(a); continue
        for ticker in a.primary_tickers:   # per-ticker scoping
            ev = assign(a, ticker)
            update_event_stats(ev, a)      # outlets, counts, headline, centroid
            emit_if_changed(ev)            # to trigger layer (D-07)

def assign(a, ticker):
    active = window.events(ticker, last_activity_within=24h, age_within=72h)

    # Layer 2: syndicated copy (also checks recently closed events)
    for ev in window.events(ticker, last_activity_within=72h):
        for m in ev.members:
            if jaccard(shingles(a), shingles(m)) >= 0.80 and not hard_conflict(a, m):
                a.syndicated_of = m.original_id()
                return ev.add(a)

    # Layer 3a: event-type rule
    if a.event_type in SINGLETON_TYPES:
        for ev in active:
            if ev.event_type == a.event_type and within(ev.last_seen, 24h) \
               and not hard_conflict_with_event(a, ev) and counterparty_ok(a, ev):
                return ev.add(a)

    # Layer 3b: semantic
    if embedder.semantic:
        t = thresholds[embedder.name]
        best_ev, best = None, -1
        for ev in active:
            s = max(cos(a.embedding, m.embedding) for m in ev.members)   # nearest member
            if s > best: best_ev, best = ev, s
        if best_ev and not hard_conflict_with_event(a, best_ev) \
           and cos(a.embedding, best_ev.centroid) >= t.t_low - 0.10:
            if best >= t.t_high:
                return best_ev.add(a)
            if best >= t.t_low and corroborated(a, best_ev):
                return best_ev.add(a)

    ev = Event.new(ticker, seed=a, event_type=a.event_type)
    ev.follows = find_followed_event(a, ticker)       # older event that would match, else None
    return window.add(ev)

def hard_conflict(a, b):
    return type_conflict(a, b) or period_conflict(a, b) or money_conflict(a, b, 0.05) \
        or direction_conflict(a, b) or counterparty_conflict(a, b)

def hard_conflict_with_event(a, ev):
    # check against the seed and the headline article, not every member (cheap and enough)
    return hard_conflict(a, ev.seed) or hard_conflict(a, ev.headline)
```

Notes:
- Process each batch in `published_at` order so clustering is deterministic on replay (D-14).
- Window maintenance: an hourly sweep closes events past lifespan and evicts them from memory (they stay in the store).
- Complexity per article: O(members in active events of one ticker). Fine for the MVP; if a ticker has a news storm (e.g. 500 items on earnings day) compare against centroids first and only the top 3 events' members.

## 11. Test plan

### 11.1 Unit tests (no model, run on the build box)

| Area | Cases |
|---|---|
| URL canonicalisation | strips `utm_*`, `fbclid`, `gclid`, `guccounter`, `.tsrc`; keeps meaningful params (`id=123`); sorts params; drops fragment; `http://www.reuters.com/x/` == `https://reuters.com/x`; AMP forms collapse; unknown wrapper left as is |
| Title normalisation | strips `UPDATE 2-`, `CORRECTED-`, `(Reuters) -`, ` - Yahoo Finance`, `(NASDAQ:NVDA)`, `$NVDA`; sets the right flags |
| Exact dedupe | same GUID twice -> 1 article; same URL via two feeds -> 1 article, 2 provider ids; changed title same URL -> 2 versions, 1 article |
| Guards | each row of the section 6 table, both directions; money parse "$490M" == "$490 million" == "$0.49 billion"; percentages alone never conflict |
| Outlets | Reuters story on reuters.com + Yahoo (provider Reuters) + 3 AP-wire local sites + 1 Business Wire release + 1 CNBC piece -> outlets {reuters, ap, cnbc}, independent_outlet_count 3, has_company_source true |
| Window | article 25h after last activity -> new event; 80h after first_seen -> new event with `follows` |
| Store parity | the same replay through `InMemoryEventStore` and a mocked `MongoEventStore` yields identical events |
| Determinism | replaying a recorded day twice gives byte-identical event assignments |

### 11.2 Merge decision tests

Semantic cases use `FixtureEmbedder` with vectors generated once on Danny's laptop by MiniLM (`scripts/gen_embedding_fixtures.py`), committed as JSON. Until those exist, mark them `@pytest.mark.needs_model` and skip. Lexical and event-type cases run everywhere.

Should MERGE:

| # | Ticker | A | B | Expected path |
|---|---|---|---|---|
| 1 | NVDA | Nvidia beats estimates as data center revenue jumps 94% | Nvidia beats estimates as data center revenue jumps 94% (Reuters) | Layer 2 syndicated |
| 2 | NVDA | UPDATE 1-Nvidia forecasts fourth-quarter revenue above estimates | Nvidia forecasts fourth-quarter revenue above estimates | Layer 2 (prefix stripped), flag is_update |
| 3 | NVDA | Nvidia beats estimates as data center revenue jumps 94% | NVIDIA Q3 earnings top Wall Street forecasts on AI chip demand | Layer 3a (both `earnings`, same day) or 3b |
| 4 | AAPL | Apple to pay $490 million to settle shareholder lawsuit over China sales | Apple agrees to $490M settlement in investor suit tied to iPhone demand in China | 3b corroborated (money match) |
| 5 | MSFT | Microsoft CEO Satya Nadella to step down, company says | Satya Nadella stepping down as Microsoft chief executive | 3a (`ceo_exit`) or 3b |
| 6 | AMZN | EXCLUSIVE: Amazon in talks to acquire Peloton | Amazon is in talks to buy Peloton, sources say | 3a (`acquirer_deal`, counterparty Peloton) |
| 7 | GOOGL | Alphabet shares fall after DOJ wins Chrome divestiture ruling | Google ordered to sell Chrome in antitrust case; Alphabet stock drops | 3b corroborated (shared "Chrome") |
| 8 | AAPL | China bans iPhone use by government officials | Beijing widens ban on Apple devices at state agencies | 3a (`regulatory_ban`) |
| 9 | NVDA | CORRECTED-Nvidia to invest $5 billion in Intel | Nvidia to invest $5 billion in Intel | Layer 2, event.corrected = true |
| 10 | MSFT | Microsoft raises quarterly dividend by 10% | Microsoft hikes dividend 10%, boosts buyback to $60 billion | 3a (`dividend_change`) |

Should NOT merge:

| # | Ticker | A | B | Blocking reason |
|---|---|---|---|---|
| 1 | NVDA | Nvidia beats estimates as data center revenue jumps 94% | Nvidia shares fall as China export ban widens | type conflict (earnings vs regulatory) / low sim |
| 2 | GOOGL | Alphabet Q3 earnings beat estimates | Alphabet Q2 earnings beat estimates | period conflict (char cosine 0.94 in our test) |
| 3 | NVDA | Nvidia stock rises 3% in premarket trading | Nvidia stock falls 3% in premarket trading | direction conflict (Jaccard 0.75) |
| 4 | MSFT | Microsoft to buy gaming studio for $2 billion | Microsoft to cut 2,000 jobs in gaming division | type conflict (deal vs layoffs) |
| 5 | AMZN | Amazon Web Services outage hits major websites | Amazon Prime Day sales hit record | low similarity |
| 6 | AMZN | Amazon in talks to buy Peloton | Amazon in talks to buy iRobot | counterparty conflict |
| 7 | AAPL | Apple unveils new iPad Pro with M5 chip | Apple faces EU fine over App Store rules | low similarity, type conflict |
| 8 | NVDA | Nvidia CFO Colette Kress to retire | Nvidia beats estimates as data center revenue jumps 94% (same day) | type conflict (exec exit vs earnings) |
| 9 | AAPL | Apple reports record Q1 revenue (Jan) | Apple reports record Q1 revenue (following year, replayed 4 days apart in test) | window / lifespan |
| 10 | MSFT, NVDA | 5 stocks to watch this week: Nvidia, Microsoft, Apple... | Nvidia beats estimates... | roundup bucket |
| 11 | NVDA, MSFT | Microsoft signs $10 billion Nvidia chip deal | (same article) | not a non-merge, but must land in one NVDA event and one MSFT event (per-ticker scoping) |

### 11.3 Calibration and replay (once real data is recorded)

1. Record 3 to 5 real days for the 5 tickers (D-14).
2. Sample about 200 candidate pairs from the 0.50 to 0.90 similarity band; Danny or a labelling agent marks same/different.
3. Pick `t_high` and `t_low` per embedder (section 5.3 rule). Commit the labelled pairs as a regression fixture.
4. Report per day: number of events, events per ticker, largest event size, number of `needs_review` flags, and 10 random merges for eyeballing.
5. Fail CI if precision on the labelled set drops below 0.95.

## 12. Risks and open questions

| Risk | Mitigation |
|---|---|
| Cause classifier (event_type) is not ready when clustering is built | Everything works without it; 3a and type guard are skipped. Thresholds stay strict |
| Model weights unreachable from build box | `HashingEmbedder` lexical mode + fixtures; real model is an optional extra installed on the laptop and baked into the Docker image |
| PyTorch install is heavy on the laptop | `potion` option or ONNX backend |
| Thresholds are not yet calibrated on our data | Strict defaults, calibration task in the plan, regression fixture |
| Ticker tagging from feeds is noisy (articles tagged NVDA that barely mention it) | Out of scope here; the relevance/ticker topic should provide `primary_tickers`. Clustering uses only primary tickers |
| Atlas M0 3-index cap | Hot path needs no search index; at most one optional vector index |

## 13. Sources

- Feedly, reducing clustering latency: https://feedly.com/engineering/posts/reducing-clustering-latency
- NewsCatcher, article deduplication: https://www.newscatcherapi.com/docs/news-api/guides-and-concepts/articles-deduplication.md
- Distill Intelligence, story clustering in company news APIs: https://www.distillintelligence.com/blog/automated-story-clustering-and-deduplication-in-company-news-apis
- Commetric, detecting near-duplicates in the news: https://medium.com/commetric/detecting-near-duplicates-in-the-news-3a276554f2a7
- Silcock et al., Noise-Robust De-Duplication at Scale: https://arxiv.org/pdf/2210.04261
- An Incremental Clustering Baseline for Event Detection on Twitter: https://arxiv.org/pdf/2412.15257
- AWS, near real-time news clustering for FSI: https://aws.amazon.com/blogs/industries/near-real-time-news-clustering-and-summarization-for-fsi
- Manku, Jain, Das Sarma, Detecting Near-Duplicates for Web Crawling (WWW 2007): https://archives.iw3c2.org/www2007/paper215.php.html
- Alonso, Fetterly, Manasse, Duplicate News Story Detection Revisited: https://www.microsoft.com/en-us/research/?p=164836
- all-MiniLM-L6-v2 model card: https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2
- potion-base-8M model card: https://huggingface.co/minishlab/potion-base-8M
- Sentence Transformers pretrained models: https://sbert.net/docs/sentence_transformer/pretrained_models.html
- Sentence Transformers efficiency (ONNX/OpenVINO): https://sbert.net/docs/sentence_transformer/usage/efficiency.html
- ONNX vs PyTorch CPU latency for SBERT: https://towardsai.com/p/machine-learning/unleashing-the-power-of-onnx-for-speedier-sbert-inference
- Voyage pricing: https://docs.voyageai.com/docs/pricing
- Voyage rate limits: https://docs.voyageai.com/docs/rate-limits
- Atlas Automated Embedding models and limits: https://www.mongodb.com/docs/vector-search/crud-embeddings/automated-embedding/models.md
- Atlas Free cluster limits: https://mongodb.com/docs/atlas/reference/free-shared-limitations/
- Atlas Vector Search compatibility and limits (3 indexes on Free): https://www.mongodb.com/docs/vector-search/deployment/compatibility-limitations.md
- Tracking parameter lists: https://doc.wikimedia.org/pywikibot/stable/_modules/scripts/tracking_param_remover.html , https://docs.rs/crate/tracking-params/0.1.6/source/src/rules.rs
