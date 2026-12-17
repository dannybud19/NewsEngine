# Research 03: Event importance scoring

Status: research note for issue #3. Feeds the Phase 2 architecture. Researched 17 Dec 2026.

Scope: how the engine decides that a news item or price move deserves Danny's attention, under D-06 (plain % price trigger, default 4%), D-07 (judge news by event type plus how fast outlets pick it up; strongest alert = heavy news plus an early move; no price prediction), D-08 (early bar about 1.5%, only with heavy news), D-13 (Claude only for events that pass the trigger, about 20 calls/day), D-14 (record and replay), D-16 (extended hours flagged), D-17 (quiet hours roll into digest).

## TL;DR

| Piece | Recommendation |
|---|---|
| Taxonomy | 16 event types, each with a default severity 0 to 10. Highest: takeover of the company, government ban / export control, unscheduled guidance or preliminary results, CEO exit, earnings result. Lowest: opinion pieces, "why the stock moved" explainers, routine insider sales |
| Classifier | Regex/keyword rules first (free, deterministic, testable). Claude only for items that are already candidates, and in the same call as the one-line summary so it costs no extra calls |
| Pickup velocity | Weighted count of distinct outlets on the same story cluster within 30 min of first sighting. Tier weights 1.0 / 0.6 / 0.25. Syndicated copies count once |
| News score | `N = 10 * severity * confidence * novelty * (0.7 + 0.3 * V)`, range 0 to 100. Heavy news = N >= 55 |
| Alert tiers | INTERRUPT: price >= 4%, or heavy news + move >= 1.5% since the news, or a confirmed critical-type event (takeover, government action, guidance, CEO exit) on its own. DIGEST: N >= 30, or price >= 2.5%, or heavy news without a move. AMBIENT: everything else relevant |
| Anti-spam | One alert per story cluster (later info updates it), price ladder 4 / 7 / 10% with re-arm below 3%, 60 min per-ticker cooldown, max 2 interrupts/hour and 6/day, quiet hours send to digest |
| Tuning | Replay recorded days with a fake clock; grid-search thresholds; pick the setting with full recall on "must alert" days within an interrupt budget of about 0 to 3 per normal day |

## 1. What the evidence says about which news moves prices

| Finding | Number | Source |
|---|---|---|
| Days with identified (classified) company news have about 2.2x the return variance of no-news days; unidentified news days are close to no-news days (1.2x) | median variance ratio 2.2 vs 1.2 | Boudoukh, Feldman, Kogan, Richardson, "Which News Moves Stock Prices? A Textual Analysis", NBER w18725 [https://www.nber.org/papers/w18725.pdf](https://www.nber.org/papers/w18725.pdf); summary [https://www.nber.org/digest/jun13/which-news-moves-stock-prices](https://www.nber.org/digest/jun13/which-news-moves-stock-prices) |
| Variance ratio by event category (event days vs no-news days) | Financial 2.9, Analyst recommendations 2.7, Acquisition 1.5, Deals 1.4, Employment 1.4, Product 1.3, Legal 1.3, Partnerships 1.1 | same paper, Table 3 |
| The paper drops "Stock price change" categories (stories that just report a move) when measuring news impact | effect, not cause | same paper |
| Strongest press-release reactions: preliminary positive results and buybacks; largest declines: preliminary negative results and FDA rejections (285,917 releases, 52 subcategories) | qualitative | CXO Advisory summary [https://www.cxoadvisory.com/fundamental-valuation/deconstructing-effects-of-corporate-news](https://www.cxoadvisory.com/fundamental-valuation/deconstructing-effects-of-corporate-news) |
| Typical announcement returns by event type (broad samples, not mega caps) | M&A target +16 to +30%; acquirer about 0 to -3%; buyback +3 to +4%; earnings surprise +1 to +3% good, -1 to -5% bad; recall/defect -2 to -8%; regulatory rejection -1 to -5%; data breach -1 to -5% | EventStudyTools comparative table [https://www.eventstudytools.com/comparative-event-type-analyses](https://www.eventstudytools.com/comparative-event-type-analyses) |
| Securities class action filing: 1-day abnormal return | -2.7% average; dismissed cases about -0.9% | AEA 2019 paper [https://aeaweb.org/conference/2019/preliminary/paper/3se4f7es](https://aeaweb.org/conference/2019/preliminary/paper/3se4f7es) |
| Stale news (resembles earlier stories) moves prices less, and the move tends to reverse | qualitative | Tetlock, "All the News That's Fit to Reprint", RFS 2011 [https://ideas.repec.org/a/oup/rfinst/v24y2011i5p1481-1512.html](https://ideas.repec.org/a/oup/rfinst/v24y2011i5p1481-1512.html) |
| More distinct newswire messages on a story means more information and less reversal | 2-sd rise in message count cuts 10-day reversal by about 3.4% of the daily return | Tetlock, "Does Public Financial News Resolve Asymmetric Information?" [https://projects.nber.org/confer/2009/MMf09/Tetlock.pdf](https://projects.nber.org/confer/2009/MMf09/Tetlock.pdf) |
| Commercial analytics filter on relevance (0 to 100, keep >= 75) and novelty (ENS = 100 means first story in a 24 h window) | thresholds used in research | RavenPack fields as described in arXiv 2307.02673 [https://arxiv.org/pdf/2307.02673](https://arxiv.org/pdf/2307.02673) |
| Non-scheduled company announcements produce jumps after release; most jumps cluster in the first trading hour | qualitative | "The Arrival of News and Return Jumps in Stock Markets" [https://arxiv.org/pdf/1901.02691](https://arxiv.org/pdf/1901.02691) |
| Mega-cap examples: NVDA average earnings reaction 8.5% since late 2022; NVDA fell almost 7% after hours on the H20 China export ban disclosure (15 Apr 2025); GOOGL rose about 0.9% the day the DOJ filed its antitrust suit (20 Oct 2020, long expected) | examples | [Seeking Alpha](https://seekingalpha.com/news/4489634-nvidia-stock-has-seen-an-average-earnings-reaction-move-of-8_5-percent-since-late-2022s-ai), [Fortune](https://fortune.com/asia/2025/04/16/nvidia-shares-trump-chip-ban-h20-china), [TechCrunch](https://techcrunch.com/2020/10/20/investors-appear-to-shrug-at-antitrust-lawsuit-aimed-at-google) |

Takeaways for design:

1. Event type matters and is cheap to detect. Financial results and guidance are the biggest movers; legal and product news are smaller on average.
2. Expected news can land with no move (GOOGL antitrust). Unexpected regulatory news can be huge (NVDA H20). So novelty and surprise matter as much as category, and the price check (D-07, D-08) is the right confirmation step instead of trying to predict.
3. Articles that only describe a price move ("Why NVDA is down today") are an effect, not a cause. They should never raise the news score on their own, but they are useful for the one-line reason.
4. Breadth of pickup is a real signal of information content (Tetlock), which backs Danny's "how many outlets pick it up quickly" rule.
5. All the abnormal-return numbers come from broad samples. Mega caps usually move less in % terms, which is why weights below are priors to be tuned by replay, not truths.

How the professional feeds tag events (for naming alignment): Dow Jones Newswires subject codes include N/ERN earnings, N/TNM takeovers/mergers, N/PER executive appointments, N/BCY bankruptcy, N/BBK buybacks, N/DIV dividends, N/SPL splits, N/ANL analyst comments, N/RTG ratings, G/SEC SEC news ([ICE help page](https://download.dataservices.theice.com/products/marketq/help/news/dj_news_codes.htm)). Boudoukh et al. use 14 categories and 56 subcategories built on Dow Jones data. Bloomberg's machine-readable news adds "news heat" (most-written-about companies across 30,000+ sources) and readership signals ([Global Custodian](https://www.globalcustodian.com/bloomberg-adds-unique-offerings-to-machine-readable-news/)). Our taxonomy maps onto these so a paid feed could be plugged in later.

## 2. Event-type taxonomy with default severity

Severity `S` is 0 to 10. "Critical" types can interrupt on their own once confirmed (see section 5).

| Type id | Covers | S | Critical? | Evidence for the weight |
|---|---|---|---|---|
| `TAKEOVER_TARGET` | Company is being acquired / receives bid | 10 | yes | M&A targets +16 to +30% (EventStudyTools). Rare for these 5, but must never be missed |
| `GOV_ACTION` | Government ban, export control, sanctions, forced divestiture, regulator blocks product | 9 | yes | NVDA H20 ban: almost -7% after hours (Fortune). Regulatory rejection -1 to -5% in broad samples |
| `GUIDANCE` | Unscheduled guidance change, preannouncement, profit warning, preliminary results | 9 | yes | Preliminary results are the strongest press-release movers (CXO); Financial category variance ratio 2.9 (Boudoukh) |
| `EXEC_EXIT` | CEO/CFO resigns, fired, dies, medical leave (unplanned) | 8 | yes if CEO | Employment category 1.4x variance; sudden executive deaths produce abnormal returns ([Johnson et al. 1985](https://www.kellogg.northwestern.edu/academics-research/research/detail/1985/an-analysis-of-the-stock-market-reaction-to-sudden/)) |
| `EARNINGS` | Scheduled quarterly results release | 8 | no (scheduled, known in advance) | Financial 2.9x; NVDA avg 8.5% reaction. Not critical alone because Danny knows the date; the price check decides |
| `MAJOR_LEGAL` | Court ruling, verdict, major settlement, regulator lawsuit filed (DOJ, FTC, EU fine) | 7 | no | Class action filing -2.7% 1-day; expected government suits can be ~0% (GOOGL 2020). Price confirms |
| `MA_ACQUIRER` | Company announces large acquisition (> ~1% of its market cap) | 6 | no | Acquirers about 0 to -3%; Acquisition 1.5x |
| `SECURITY_INCIDENT` | Data breach, major outage, recall, safety defect | 6 | no | Recall/defect -2 to -8%; breach -1 to -5% |
| `EXEC_CHANGE_PLANNED` | Announced succession, new CFO, board change | 5 | no | Employment 1.4x; planned changes usually priced calmly |
| `BIG_DEAL` | Major contract, strategic partnership, large customer win/loss | 5 | no | Deals 1.4x, Partnerships 1.1x; deals tend to be positive (NBER digest) |
| `CAPITAL_ACTION` | Buyback, dividend change, stock split, large debt/equity raise | 4 | no | Buyback +3 to +4%, split +1 to +3% (broad samples); for mega caps usually announced with earnings |
| `ANALYST` | Rating change, big target change by a major bank | 4 | no | Analyst recs 2.7x variance overall, but single calls on mega caps rarely move them far; good digest material |
| `PRODUCT` | Product launch, keynote announcements, roadmap | 3 | no | Product 1.3x |
| `LEGAL_MINOR` | New class action filing, patent suit, minor probe | 3 | no | Dismissed suits about -0.9%; most filings are noise for mega caps |
| `INSIDER` | Form 4 insider sales/buys | 1 | no | Mega-cap executive sales are mostly pre-planned |
| `PRICE_EXPLAINER` | "Why X is up/down", "X stock jumps", market wraps | 0 | no | Effect, not cause (Boudoukh drop these). Kept only to help write the reason line |
| `OPINION` | "3 reasons to buy", previews, listicles, price targets by bloggers | 0 | no | No information content; dominates free feeds |
| `OTHER` | Relevant but unclassified | 2 | no | Only gets promoted if velocity is very high (see 3.3) |

Out of scope for MVP (VISION): macro, politics, commodities, supplier/competitor links. Map them to `OTHER` with S = 0 unless the article names the company as directly affected (e.g. an export rule naming NVDA becomes `GOV_ACTION`).

## 3. Classifier: rules first, Claude only for candidates

### 3.1 Pipeline

```
raw item
  -> relevance gate   (is this really about one of the 5 tickers?)
  -> rule classifier  (type, confidence, polarity hint)
  -> cluster + novelty (is this a new story or another copy?)
  -> velocity update  (distinct weighted outlets in first 30 min)
  -> news score N
  -> candidate?  (N >= 30, or price trigger active, or OTHER with V >= 0.8)
        yes -> Claude: confirm type + one-line reason (one call, shared with summary)
        no  -> stored as ambient
```

### 3.2 Relevance gate (cheap)

| Check | Rule | Score |
|---|---|---|
| Ticker tag from provider | Provider lists the ticker | +40 |
| Headline mentions company name, ticker, or alias (`Nvidia`, `NVDA`, `Jensen Huang`) | case-insensitive word match | +50 |
| Body mentions only | first 2 paragraphs | +20 |
| Multi-ticker roundup (>= 4 tickers tagged) | penalty | -30 |

Keep items with relevance >= 60 (same spirit as RavenPack REL >= 75 in research use). Aliases live in config per ticker.

### 3.3 Rule classifier

Match on the headline first (strong), then the first 300 chars of the summary (weaker). First check the negative patterns, which force `OPINION` or `PRICE_EXPLAINER`.

| Type | Positive patterns (regex, case-insensitive, examples) | Negative / downgrade patterns |
|---|---|---|
| `OPINION` | `\b(should you|is it time to|reasons? to (buy|sell)|stock to (buy|watch)|could|might|prediction|vs\.?)\b`, headline ends in `?`, sources tagged as contributor/blog | |
| `PRICE_EXPLAINER` | `\bwhy .* (stock|shares) (is|are) (up|down|rising|falling)`, `\b(stock|shares) (jump|soar|surge|slide|sink|tumble|fall)s?\b` with no other type match, `market (wrap|update|movers)` | |
| `TAKEOVER_TARGET` | `\b(to acquire|to buy|takeover (bid|offer)|agree(s|d)? to be (acquired|bought)|buyout)\b` with the watched company as object | `rumou?r|report(edly)?|in talks` sets confidence 0.6 |
| `GOV_ACTION` | `\b(export (ban|curb|control|restriction)s?|banned|sanction(s|ed)|blocks? (sale|deal)|national security|entity list|forced to (sell|divest)|ban on)\b` | `considering|weighs|could` confidence 0.6 |
| `GUIDANCE` | `\b(cuts?|raises?|lowers?|withdraws?|reaffirms?) (its |full[- ]year |annual |quarterly )?(guidance|outlook|forecast)\b`, `profit warning`, `preliminary (results|revenue)`, `\bwarns\b` | `reaffirms` lowers S by 4 |
| `EXEC_EXIT` | `\b(ceo|cfo|chief executive|chief financial).{0,40}(resign|step(s|ping)? down|depart|ousted|fired|exit|leave|retire|dies|died|medical leave)` | `retire` with date > 6 months out maps to `EXEC_CHANGE_PLANNED` |
| `EARNINGS` | `\b(q[1-4]|quarter(ly)?|fiscal) (results|earnings)\b`, `\b(beats?|miss(es)?) (estimates|expectations)\b`, `\beps\b`, `reports? (revenue|earnings)` | `preview|what to expect|ahead of` maps to `OPINION` |
| `MAJOR_LEGAL` | `\b(judge|court|jury|ruling|verdict|rules? (that|against|in favou?r)|settle(s|ment)|fined?|doj|ftc|sec charges|european commission)\b` | |
| `LEGAL_MINOR` | `\b(class action|lawsuit filed|sues?|patent (suit|infringement)|investigation (into|of))\b` | law-firm press releases ("investors who lost money") map to `OPINION` |
| `MA_ACQUIRER` | watched company is subject of `acquire|buy|purchase|merge with` + deal size `\$\d+(\.\d+)? ?(b|bn|billion)` | |
| `SECURITY_INCIDENT` | `\b(data breach|hack(ed)?|outage|recall(s|ed)?|vulnerability|defect)\b` | |
| `EXEC_CHANGE_PLANNED` | `\b(names?|appoints?|hires?) .{0,30}(ceo|cfo|chief|president|board)\b`, `succession` | |
| `BIG_DEAL` | `\b(partnership|partners with|contract|deal with|agreement with|multi-?year|order)\b` + size or major counterparty | |
| `CAPITAL_ACTION` | `\b(buyback|repurchase|dividend|stock split|share split|bond (sale|offering)|raises \$)\b` | |
| `ANALYST` | `\b(upgrade[sd]?|downgrade[sd]?|initiates? coverage|price target|overweight|underweight|outperform)\b` | |
| `PRODUCT` | `\b(launch(es)?|unveil(s)?|announces? new|keynote|release(s)?)\b` | |
| `INSIDER` | `\b(form 4|insider (sell|sale|buy)|sells? shares)\b` | |

Confidence: headline match 0.85, summary-only match 0.6, hedge word ("reportedly", "in talks", "considering", "could") multiplies by 0.7. If two types match, keep the higher S and note the second. Primary sources (SEC 8-K filing, company IR release) set confidence to 0.95 regardless of wording.

Why rules first: a recent benchmark on 12-category financial news classification found GPT-4o few-shot cost about $205 and 1.6 hours per 10,000 articles versus fractions of a cent for a small fine-tuned model, with comparable or better F1 for the small model in most categories ([arXiv 2412.03527](https://arxiv.org/html/2412.03527v1)). For 5 tickers the volume is small, but D-13 caps Claude at about 20 calls/day, so rules must do the bulk. Rules are also deterministic, which makes replay tuning possible.

### 3.4 Claude, only for candidates

- Trigger: item is a candidate (section 3.1) and not yet confirmed for its cluster.
- One call per story cluster, not per article. Same call returns the one-line summary required by D-13, so classification is free on top of the summary budget.
- Prompt returns strict JSON: `{"type": <enum>, "confidence": 0-1, "is_new_information": bool, "direction_hint": "pos|neg|mixed|unclear", "reason": "<= 20 words"}`. `direction_hint` is description only, never used as a prediction.
- Merge rule: if Claude type differs from rule type, use Claude type when Claude confidence >= 0.7; recompute N. If Claude says `is_new_information = false`, set novelty to 0.3.
- Budget guard: if calls today >= 20, skip Claude and use rule type; the alert still goes out with a template reason ("NVDA -5.2%, news: export restriction (rule-classified)"). D-02: availability over polish.

### 3.5 Clustering and novelty

- Cluster key: same ticker + normalized headline similarity >= 0.85 (token Jaccard or embedding cosine via Mongo vector search, D-11) within 24 h. Primary-source items (8-K, press release) seed the cluster when present.
- Novelty: 1.0 for a new cluster; 0.3 if the cluster resembles one from the past 7 days with the same type (stale news, Tetlock 2011); 0.5 for scheduled `EARNINGS` follow-ups after the first hour.

## 4. Pickup velocity and source tiers

### 4.1 Source tiers

| Tier | Weight | Examples | Notes |
|---|---|---|---|
| 0 Primary | 1.0 and sets confidence 0.95 | SEC EDGAR 8-K, company IR / press release, PR Newswire, Business Wire, GlobeNewswire | Confirms the fact. Counts as one outlet |
| 1 Major newsroom | 1.0 | Reuters, Bloomberg, Dow Jones / WSJ, Associated Press, CNBC, Financial Times | Independent reporting |
| 2 Financial / tech press | 0.6 | MarketWatch, Barron's, Benzinga newsdesk, Investing.com, Fortune, Business Insider, TechCrunch, The Verge, Yahoo Finance originals | |
| 3 Aggregators, blogs, contributors | 0.25 | Seeking Alpha contributors, Motley Fool, Zacks, InvestorPlace, 24/7 Wall St, law-firm releases | Often opinion; never enough alone |
| Syndicated copy | 0 extra | Yahoo or MSN republishing a Reuters/AP story | Count the original outlet once |

Unknown domains default to tier 3. Tier table lives in config, keyed by domain.

### 4.2 Velocity metric

```
W(cluster) = sum of tier weights of DISTINCT outlets whose first item on the
             cluster was first_seen within T_vel = 30 min of the cluster's first_seen
V(cluster) = 1 - exp(-W / k),  k = 2.0
```

| W | V | Example |
|---|---|---|
| 0.25 | 0.12 | one blog |
| 1.0 | 0.39 | one wire or Reuters |
| 2.0 | 0.63 | Reuters + Bloomberg |
| 3.2 | 0.80 | Reuters, Bloomberg, CNBC, one tier 2 |
| 5.0 | 0.92 | broad pickup |

Notes:
- Use `first_seen` (when our poller saw it), not the publisher's timestamp. Free feeds backfill and timestamps can be wrong; replay must reproduce what the engine actually knew.
- Velocity keeps updating after 30 min for display, but the score uses the 30-min value (frozen), so a story cannot keep re-triggering as late pickup arrives.
- Scheduled earnings get high velocity automatically; that is fine because the price check still gates interrupts.
- `OTHER` items with V >= 0.8 become candidates: lots of top-tier pickup on something the rules missed is worth one Claude call.

## 5. Scoring formula and alert tiers

### 5.1 News score

```
N = 10 * S * confidence * novelty * (0.7 + 0.3 * V)        # 0..100
heavy    = N >= 55
critical = type.critical and heavy and confidence >= 0.9 and novelty == 1
           and (tier0_source or distinct_tier1_outlets >= 2)
```

Worked examples:

| Case | S | conf | nov | V | N | Class |
|---|---|---|---|---|---|---|
| NVDA 8-K: export ban, Reuters + Bloomberg + CNBC in 10 min | 9 | 0.95 | 1 | 0.80 | 80 | heavy + critical |
| AAPL CEO resigns, wire + Reuters + Bloomberg | 8 | 0.95 | 1 | 0.80 | 71 | heavy + critical |
| MSFT quarterly results release | 8 | 0.95 | 1 | 0.92 | 74 | heavy, not critical (scheduled) |
| GOOGL "reportedly in talks to buy X for $20B", Bloomberg only | 6 | 0.6 | 1 | 0.39 | 29 | ambient (digest once confirmed) |
| AMZN downgrade at a major bank, 3 outlets | 4 | 0.85 | 1 | 0.63 | 30 | digest |
| "3 reasons to buy NVDA" | 0 | | | | 0 | ignored |

Note: critical is a confirmation rule, not a higher N bar, because the formula caps N at 10 * S * confidence (an S = 8 type can never pass 80). A critical event must be heavy, a critical type, high-confidence, new, and confirmed by a primary source or two top-tier newsrooms. A "reportedly in talks" story (confidence 0.6) can never be critical on its own. A headline-only rule match (confidence 0.85) becomes critical once a primary source arrives or Claude confirms the type with confidence >= 0.9.

### 5.2 Price inputs

| Field | Definition |
|---|---|
| `move_day` | % change vs previous regular-session close (D-06). In extended hours use the latest quote/trade vs previous close |
| `move_since_news` | % change from the price at cluster `first_seen` to now, max over the next 60 min |
| `extended` | true if 04:00 to 09:30 or 16:00 to 20:00 ET (D-16) |
| `confirmed` | move held for 2 consecutive polls (or 2 one-minute bars). Guards against bad prints, especially in thin extended-hours trading |

### 5.3 Decision table

Evaluated on every new news cluster update and every price poll, per ticker.

| Priority | Condition | Tier | Reason line template |
|---|---|---|---|
| P1 | heavy and abs(move_since_news) >= 1.5% and confirmed (D-07, D-08) | INTERRUPT | "{T} {move}: {reason}" |
| P2 | abs(move_day) >= 4% and confirmed (D-06) | INTERRUPT | with news: as P1; without: "{T} {move}, no clear news yet" (updated when news lands) |
| P2 | critical (news alone) | INTERRUPT | "{T}: {reason} (price not moved yet)" |
| P3 | heavy and abs(move) < 1.5% | DIGEST | |
| P3 | N >= 30 | DIGEST | |
| P3 | abs(move_day) >= 2.5% | DIGEST | |
| P4 | relevant, anything else | AMBIENT (stored, visible via API, no push) | |

Modifiers:
- `extended`: same thresholds, alert labelled "extended hours" (D-16). Config `extended_price_multiplier` default 1.0 if Danny later wants a higher bar for thin sessions.
- Quiet hours (D-17): outside configured work hours, INTERRUPT becomes `DIGEST_PRIORITY` (top of the "while you were away" digest, D-10). Optional `quiet_breakthrough_pct` (default off, null) if Danny ever wants e.g. 10% moves to break through.
- Direction: alerts state the direction of the move that happened. Nothing predicts the next move (D-07).

### 5.4 Cooldown and hysteresis

| Rule | Default | Why |
|---|---|---|
| One alert per story cluster | always | Later pickup or Claude summary edits the existing alert (`alert.updated` on the event stream), no new push |
| Upgrade allowed once | DIGEST to INTERRUPT when price confirms | Heavy news first, move later is the strongest case and should still interrupt |
| Price ladder | interrupt at 4%, then 7%, then 10% (step 3%) | Big days deserve one more ping, not one per tick |
| Re-arm (recovery threshold) | level re-arms only after abs(move_day) falls below 3% | Datadog-style recovery threshold prevents flapping around 4% ([Datadog](https://www.datadoghq.com/blog/introducing-recovery-thresholds.md)) |
| Per-ticker cooldown | 60 min between interrupts for the same ticker, unless priority is higher than the last one | |
| Global budget | max 2 interrupts/hour, 6/day; overflow goes to DIGEST_PRIORITY | Attention filter is the product (VISION) |
| Daily reset | reference prices and ladders reset at 04:00 ET | Pre-market is a new session |

### 5.5 Pseudocode

```python
HEAVY, DIGEST_N, CRIT_CONF = 55, 30, 0.9
PRICE_TRIGGER, EARLY_BAR, DIGEST_PRICE = 4.0, 1.5, 2.5
LADDER_STEP, REARM_BELOW = 3.0, 3.0

def news_score(c):  # c = story cluster
    v = 1 - math.exp(-c.weighted_outlets_30m / 2.0)
    return 10 * c.severity * c.confidence * c.novelty * (0.7 + 0.3 * v)

def decide(ticker, now, clusters, px, state, cfg):
    best = None
    for c in clusters.active(ticker, within_hours=24):
        n = news_score(c)
        heavy = n >= HEAVY
        critical = (c.type.critical and heavy and c.confidence >= CRIT_CONF
                    and c.novelty == 1 and c.confirmed_by_top_tier)
        early = px.move_since(c.first_seen, window_min=60)
        if heavy and abs(early) >= EARLY_BAR and px.confirmed:
            cand = Alert("INTERRUPT", 1, ticker, c, early)
        elif critical:
            cand = Alert("INTERRUPT", 2, ticker, c, px.move_day)
        elif heavy or n >= DIGEST_N:
            cand = Alert("DIGEST", 3, ticker, c, px.move_day)
        else:
            cand = Alert("AMBIENT", 4, ticker, c, px.move_day)
        best = min_priority(best, cand)

    level = state.next_price_level(ticker)          # 4, 7, 10 ...
    if abs(px.move_day) >= level and px.confirmed:
        best = min_priority(best, Alert("INTERRUPT", 2, ticker, best_news(clusters, ticker), px.move_day))
    elif abs(px.move_day) >= DIGEST_PRICE:
        best = min_priority(best, Alert("DIGEST", 3, ticker, None, px.move_day))
    if abs(px.move_day) < REARM_BELOW:
        state.reset_ladder(ticker)

    return apply_gates(best, now, state, cfg)

def apply_gates(a, now, state, cfg):
    if a is None:
        return None
    if a.cluster and state.already_alerted(a.cluster, a.tier):
        return state.update_existing(a)             # edit, no new push
    if a.tier == "INTERRUPT":
        if not cfg.in_work_hours(now) and not breaks_through(a, cfg):
            a.tier = "DIGEST_PRIORITY"
        elif state.ticker_cooldown(a.ticker, now) and a.priority >= state.last_priority(a.ticker):
            a.tier = "DIGEST_PRIORITY"
        elif state.interrupts_last_hour(now) >= 2 or state.interrupts_today(now) >= 6:
            a.tier = "DIGEST_PRIORITY"
    a.extended = is_extended(now)
    state.record(a)
    return a
```

### 5.6 Config defaults (proposed `config.yaml` block)

```yaml
scoring:
  heavy_news: 55
  critical_min_confidence: 0.9
  critical_min_tier1_outlets: 2
  digest_news: 30
  velocity_window_min: 30
  velocity_k: 2.0
  relevance_min: 60
price:
  trigger_pct: 4.0          # D-06
  early_bar_pct: 1.5        # D-08
  digest_pct: 2.5
  ladder_step_pct: 3.0
  rearm_below_pct: 3.0
  confirm_polls: 2
  early_window_min: 60
  extended_price_multiplier: 1.0
alerts:
  ticker_cooldown_min: 60
  max_interrupts_per_hour: 2
  max_interrupts_per_day: 6
  quiet_breakthrough_pct: null
claude:
  max_calls_per_day: 20     # D-13
  override_min_confidence: 0.7
```

## 6. Evaluating thresholds by replay (D-14)

### 6.1 What to record

| Stream | Fields |
|---|---|
| News items | provider, url, outlet domain, headline, summary, tickers, publisher_ts, `first_seen_ts`, raw payload |
| Prices | per ticker 1-min bars (or every poll) incl. extended hours, previous close, source |
| Engine decisions | cluster id, rule type, N, V, Claude output, alert tier, gate that changed it |
| Feedback | Danny marks alerts useful / not useful (later via API endpoint) |

### 6.2 Replay harness

- Inject a fake clock; feed recorded items in `first_seen_ts` order and prices in time order. Never use data with a timestamp later than the fake "now" (no look-ahead; publisher timestamps that disagree are logged, not trusted).
- Claude responses are recorded and replayed from cache, so replays are free and deterministic.
- Output per run: list of alerts with tier, latency, and the inputs that caused them.

### 6.3 Labels and metrics

| Metric | Definition | Target (initial) |
|---|---|---|
| Must-alert recall | share of "must" events that produced an INTERRUPT (or DIGEST_PRIORITY in quiet hours) | 100% |
| Interrupts per normal day | median over replayed days without a must event | 0 to 2 |
| Interrupt precision | share of interrupts Danny would label useful | >= 70% to start |
| Latency | first_seen of the cause to alert, median | < 5 min (limited by free-feed polling) |
| Duplicate rate | pushes per story cluster | 1.0 |
| Claude calls per day | | <= 20 |

"Must" events (golden set): any day with abs(close-to-close) >= 4%, every earnings release, and known historic cases. Fixture ideas that also become unit tests:

| Fixture | Expected |
|---|---|
| NVDA H20 export ban disclosed after close, 15 Apr 2025, almost -7% after hours | INTERRUPT P1, extended label |
| GOOGL DOJ antitrust suit, 20 Oct 2020, stock about +0.9% | DIGEST (heavy news, no move) |
| A quiet day full of OPINION and PRICE_EXPLAINER articles | zero interrupts |
| Price drifts 3.8% to 4.1% to 3.9% to 4.2% | one interrupt (hysteresis) |
| Same story from 8 outlets over 2 hours | one alert, updated |
| Heavy news at 22:00 UK (quiet hours) | DIGEST_PRIORITY |

### 6.4 Tuning loop

Grid search on recorded days:

| Parameter | Grid |
|---|---|
| heavy_news | 45, 55, 65 |
| early_bar_pct | 1.0, 1.5, 2.0 (D-08 default 1.5) |
| velocity_window_min | 15, 30, 60 |
| velocity_k | 1.5, 2.0, 3.0 |
| critical_min_confidence | 0.8, 0.9, 0.95 |

Pick the setting with 100% must-alert recall, then the fewest interrupts per normal day, then the lowest latency. Keep D-06 (4%) and D-08 (1.5%) fixed unless Danny changes them; the grid is for the news side. Re-run monthly as the recorded set grows. Severity weights can later be refit from data: for each type, median abs(move_since_news) over 60 min across recorded clusters, scaled to 0 to 10, compared with the priors in section 2.

## 7. Open questions for the orchestrator (suggested O-decisions)

1. Should critical news interrupt with no price move (P2 above)? D-07 says strongest = news + move, but a confirmed takeover or CEO death after hours should probably not wait. Recommendation: yes, with the strict confirmation rule in 5.1.
2. Should a 4% move with no news interrupt immediately or wait up to 5 min for a cause? Recommendation: interrupt immediately ("no clear news yet"), then update the same alert. Matches D-02 (never blank) and D-06.
3. Scheduled earnings: Danny may want a separate "earnings out" ambient note even when the move is small. Out of scope for scoring; easy to add.

## Sources

- Boudoukh, Feldman, Kogan, Richardson, Which News Moves Stock Prices? A Textual Analysis, NBER w18725: https://www.nber.org/papers/w18725.pdf
- NBER Digest summary: https://www.nber.org/digest/jun13/which-news-moves-stock-prices
- CXO Advisory, Deconstructing effects of corporate news: https://www.cxoadvisory.com/fundamental-valuation/deconstructing-effects-of-corporate-news
- EventStudyTools, Comparative event type analyses: https://www.eventstudytools.com/comparative-event-type-analyses
- Securities class action filing returns (AEA 2019): https://aeaweb.org/conference/2019/preliminary/paper/3se4f7es
- Tetlock, All the News That's Fit to Reprint (RFS 2011): https://ideas.repec.org/a/oup/rfinst/v24y2011i5p1481-1512.html
- Tetlock, Does Public Financial News Resolve Asymmetric Information?: https://projects.nber.org/confer/2009/MMf09/Tetlock.pdf
- RavenPack field definitions as used in arXiv 2307.02673: https://arxiv.org/pdf/2307.02673
- The Arrival of News and Return Jumps in Stock Markets: https://arxiv.org/pdf/1901.02691
- Johnson et al. 1985, sudden executive deaths: https://www.kellogg.northwestern.edu/academics-research/research/detail/1985/an-analysis-of-the-stock-market-reaction-to-sudden/
- Dow Jones news codes (ICE help): https://download.dataservices.theice.com/products/marketq/help/news/dj_news_codes.htm
- Bloomberg machine-readable news (news heat, readership): https://www.globalcustodian.com/bloomberg-adds-unique-offerings-to-machine-readable-news/
- LLM vs small model financial news classification cost/accuracy: https://arxiv.org/html/2412.03527v1
- NVDA average earnings move 8.5%: https://seekingalpha.com/news/4489634-nvidia-stock-has-seen-an-average-earnings-reaction-move-of-8_5-percent-since-late-2022s-ai
- NVDA H20 export ban reaction: https://fortune.com/asia/2025/04/16/nvidia-shares-trump-chip-ban-h20-china
- GOOGL DOJ suit reaction: https://techcrunch.com/2020/10/20/investors-appear-to-shrug-at-antitrust-lawsuit-aimed-at-google
- Datadog recovery thresholds (hysteresis): https://www.datadoghq.com/blog/introducing-recovery-thresholds.md
