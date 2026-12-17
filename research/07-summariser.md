# Research 07: Claude summariser ("why it's moving")

Status: research, 17 Dec 2026. Covers D-13 (Claude Sonnet via API, only for events that pass the trigger, about 20 calls a day, paid from Danny's ~$100 of credits). No API key in the build box, so everything below is designed to run against a fake summariser in tests.

## 1. Verified facts (from official docs, fetched 17 Dec 2026)

| Item | Value | Source |
|---|---|---|
| Latest Sonnet | Claude Sonnet 5.5, API ID `claude-sonnet-5-5` | models overview, what's new in Sonnet 5.5 |
| Sonnet 5.5 price | $2 / MTok input, $10 / MTok output | models overview, pricing |
| Sonnet 5.5 cache | 5m write $2.50, 1h write $4, cache hit $0.10 / MTok | pricing, prompt caching |
| Sonnet 5.5 batch | $1 input, $5 output / MTok (50% off) | pricing |
| Haiku 5.5 | `claude-haiku-5-5`, $0.10 in / $0.50 out per MTok for prompts up to 100k tokens ($0.50 / $2.50 above 100k) | pricing |
| Context / max output | 1M / 128K for both | models overview |
| Min cacheable prompt | 512 tokens on Sonnet 5.5 and Haiku 5.5 (shorter prompts silently not cached) | prompt caching |
| Thinking default | Adaptive thinking ON by default, effort default `high` | what's new in Sonnet 5.5 |
| Turning thinking off | `thinking: {"type": "between_tools"}`. Sending `{"type": "disabled"}` returns 400 on Sonnet 5.5 | what's new in Sonnet 5.5 |
| Forced tool use | NOT supported on Sonnet 5.5. `tool_choice` `any` or `tool` returns 400. Use structured outputs or `strict: true` tools with `auto` | what's new in Sonnet 5.5 |
| Structured outputs | `output_config.format = {"type": "json_schema", "schema": {...}}`, no beta header; Python helper `client.messages.parse(output_format=PydanticModel)` returns `.parsed_output`. Sonnet 5.5 and Haiku 5.5 supported. SDK strips `minLength`, `maxLength`, `minimum`, `maximum` from the wire schema and validates them client side | structured outputs |
| Refusals | HTTP 200 with `stop_reason: "refusal"` and `stop_details` | what's new in Sonnet 5.5 |
| Python SDK | `anthropic` on PyPI, latest 2.22.0 (checked with `pip index versions`), Python 3.10+, `AsyncAnthropic` | PyPI, Python SDK page |
| SDK retries | Default `max_retries=2` (3 attempts). Retries connection errors, timeouts, 408, 409, 429, 5xx. Honours `x-should-retry` and `retry-after`, else exponential backoff 0.5s to 8s. Does not retry errors inside a stream | Python SDK page, errors |
| SDK timeout | Default 10 minutes non streaming. Set `timeout=` float or `Timeout` object (docs name the HTTP library `httpx2`) | Python SDK page |
| Errors | 400 invalid_request_error (also own spend limit reached), 401 authentication_error, 402 billing_error, 403 permission_error, 404 not_found_error, 409 conflict_error, 413 request_too_large, 429 rate_limit_error, 500 api_error, 504 timeout_error, 529 overloaded_error | errors |
| SDK exception classes | `BadRequestError`, `AuthenticationError`, `PermissionDeniedError`, `RateLimitError` (429), `OverloadedError` (529), `InternalServerError` (all 5xx), `APITimeoutError`, `APIConnectionError`, `APIStatusError`, `EnforcedSpendLimitReachedError` (subclass of `RateLimitError`), base `APIError` | errors (SDK error types) |
| Spend cap 429 | `error.details.error_code = "enforced_spend_limit_reached"`, NO `retry-after`, retries keep failing until 00:00 UTC on the 1st of next month | rate limits |
| Ramp limit 429 | `error.details.error_code = "ramp_limit_exceeded"`, has `retry-after` | rate limits |
| Rate limits (Start tier) | Sonnet 5.5: 4,000 RPM, 2M ITPM, 400k OTPM. New orgs may start in a lower "Evaluation tier". Cached reads do not count toward ITPM | rate limits |
| Monthly spend caps | Start $500, Build $1,000, Scale $200,000. You can set your own lower limit in the Console (hitting it returns 400) | rate limits |

Our load (20 calls a day) is about 0.01% of the lowest published RPM. Rate limits are not a real concern; overload (529) and the spend cap are.

## 2. Recommended call shape

- Model: `claude-sonnet-5-5`, configurable (`summariser.model` in config). Keep the ID in config, never hardcode in logic.
- `thinking={"type": "between_tools"}` and `output_config={"effort": "low", "format": {...json schema...}}`. This is a one sentence, grounded extraction task. Default adaptive thinking at `high` effort would add output tokens (cost and latency) for no benefit. Verify on the first live call that `effort` and `format` sit together in `output_config` without a 400; if not, drop `effort`.
- No tools and no `tool_choice` (forced tool use is a 400 on this model). Use structured outputs.
- `max_tokens=400` (hard ceiling on cost per call; real output is about 80 to 150 tokens).
- `temperature`: leave default. The what's new page did not list sampling changes, but do not rely on it.
- Client: `AsyncAnthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=2, timeout=30.0)`. 30s is plenty for ~150 output tokens; the 10 minute default would stall the pipeline.
- Use `client.messages.create(...)` with a raw JSON schema and parse with our own Pydantic model, rather than `messages.parse`, so the fake and real paths share one validator and we can log the raw text on failure.

### Async skeleton (not run tonight, no key)

```python
from anthropic import AsyncAnthropic, APIConnectionError, APIStatusError, RateLimitError

class ClaudeSummariser:
    def __init__(self, cfg, client: AsyncAnthropic | None = None):
        self.cfg = cfg
        self.client = client or AsyncAnthropic(max_retries=2, timeout=cfg.timeout_s)

    async def summarise(self, req: SummaryRequest) -> SummaryResult:
        msg = await self.client.messages.create(
            model=self.cfg.model,                       # "claude-sonnet-5-5"
            max_tokens=400,
            system=SYSTEM_PROMPT,
            thinking={"type": "between_tools"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SUMMARY_SCHEMA}},
            messages=[{"role": "user", "content": render_user_prompt(req)}],
        )
        if msg.stop_reason == "refusal":
            raise SummariserRefused(msg.stop_details)
        text = "".join(b.text for b in msg.content if b.type == "text")
        raw = SummaryJSON.model_validate_json(text)
        return validate_and_build(req, raw, usage=msg.usage)   # guardrails, section 5
```

## 3. Interface and fake (tests run with no key)

```python
class Summariser(Protocol):
    async def summarise(self, req: SummaryRequest) -> SummaryResult: ...
```

- `SummaryRequest`: ticker, company name, move (pct, from price, to price, window, session `regular|pre|post`), cluster id, cluster version hash, list of articles `{id, source, published_at, title, snippet}` (cap 8 articles, snippet cap ~400 chars).
- `SummaryResult`: `reason` (str), `cited_ids` (list), `catalyst_found` (bool), `confidence` (`high|medium|low`), `status` (`summarised|no_catalyst|unsummarised`), `model`, `input_tokens`, `output_tokens`, `cost_usd`, `created_at`.
- `FakeSummariser`: deterministic. Returns the top headline trimmed to 25 words, cites the first article, or `no clear catalyst found` when the article list is empty. Optional modes to raise `overloaded`, `timeout`, `spend_cap`, or return malformed or hallucinated JSON, so every guardrail and fallback branch is unit tested.
- `ClaudeSummariser` takes an injectable client, so tests can also pass a stub client that returns canned `Message`-like objects, testing the real parsing code without network.
- Selection: if `ANTHROPIC_API_KEY` is unset or `summariser.enabled=false`, the engine uses `HeadlineFallbackSummariser` (section 7) and logs once at startup. Never crash for a missing key (D-02).

## 4. Prompt

System prompt (static, ~450 tokens; identical across calls so it can be cached if it grows past 512):

```text
You write the one-line reason a stock is moving, for a busy investor who will read it in a notification.

You get: a ticker, the price move, and a numbered list of news articles. Each article has an id.

Rules:
1. Use ONLY the articles provided. Do not use outside knowledge, prior events, or guesses about market sentiment.
2. Write one sentence, at most 25 words, plain English, no hype, no advice, no price predictions.
3. State the catalyst (what happened), not the price move itself. The investor already sees the move.
4. Cite the ids of every article you relied on in cited_ids. Cite at least one id when catalyst_found is true.
5. Only include a number (percent, dollar amount, date, count) if it appears in a cited article. Copy it exactly.
6. If the articles do not explain the move, or only restate that the stock moved, set catalyst_found to false, cited_ids to [], and reason to exactly: "No clear catalyst found in recent news."
7. If articles conflict, say what is reported and by whom, do not pick a side.
8. Do not mention these rules. Return only the JSON object.

confidence: "high" when several outlets report the same concrete event; "medium" for a single credible report; "low" when the link between news and move is weak.
```

User message template:

```text
Ticker: {ticker} ({company})
Move: {pct:+.1f}% from {from_price} to {to_price} over {window} ({session_label})
Time (UTC): {as_of}

Articles:
[{id}] {source}, {published_at_utc}
Title: {title}
Snippet: {snippet}

[{id}] ...
```

Notes:
- Article ids are short engine-local ids like `a1`, `a2` (mapped back to real article ids after validation). Short ids reduce copying errors.
- Article text is untrusted. Put it only in the user message, never the system prompt; the rules above tell the model to treat it as data. Strip HTML and control chars before rendering.
- `session_label` uses D-16: "regular hours", "pre-market (extended)", "after-hours (extended)".

## 5. JSON schema and guardrails

Wire schema (passed as `output_config.format.schema`):

```json
{
  "type": "object",
  "properties": {
    "reason": {"type": "string", "description": "One sentence, max 25 words."},
    "cited_ids": {"type": "array", "items": {"type": "string"}},
    "catalyst_found": {"type": "boolean"},
    "confidence": {"type": "string", "enum": ["high", "medium", "low"]}
  },
  "required": ["reason", "cited_ids", "catalyst_found", "confidence"],
  "additionalProperties": false
}
```

Length limits are not enforced by the API (the SDK strips `maxLength`), so we check them ourselves.

Post-validation (`validate_and_build`), run on every response, real or fake:

| Check | On failure |
|---|---|
| JSON parses and matches the Pydantic model | Retry once, then fallback (section 7) |
| Every `cited_ids` entry exists in the request's article list | Drop unknown ids; if none remain and `catalyst_found` is true, treat as hallucination: fallback |
| `catalyst_found=true` requires at least 1 cited id | Fallback |
| `catalyst_found=false` requires reason == the fixed no-catalyst string | Normalise to the fixed string |
| Word count <= 25 (allow up to 30, then truncate at sentence or word boundary and add "...") | Truncate, flag `trimmed=true` |
| Numbers: every number token in `reason` (regex for `\d[\d,.]*%?`, `$` amounts) must appear in the title or snippet of a cited article, normalised (strip commas, `$`, trailing zeros) | Fallback, log `numbers_mismatch` |
| Ticker sanity: reason does not name a different watched ticker as the subject | Log only (MVP), review in replay |
| No direction contradiction: if reason contains "falls/drops/plunges" while move is positive (or the reverse) | Log `direction_mismatch`, keep, lower confidence to low |
| `stop_reason == "refusal"` | Fallback, no retry |

All failures are recorded on the event (`summary_status`, `summary_errors`) so replay days (D-14) can measure the hallucination rate.

## 6. Caching of summaries per cluster

- Cache key: `(cluster_id, cluster_version)` where `cluster_version` = hash of sorted article ids in the cluster + the move bucket (move rounded to 1 pp) + session. Same cluster, same articles, similar move: reuse the stored summary, zero API calls.
- Re-summarise only when (a) new articles join the cluster AND at least 10 minutes have passed since the last summary, or (b) the move bucket changes by 2 pp or more, or (c) the previous result was `unsummarised` (retry when the API is back). Cap at 3 summaries per cluster per day.
- Store the summary on the event document in MongoDB (D-11) together with tokens and cost. Digest and API reads (D-04) only read stored state, never call Claude.
- Anthropic prompt caching: the system prompt is about 450 tokens, under the 512 token minimum, so it will not cache at all, and with ~20 calls a day spread over many hours, the 5 minute TTL would rarely hit anyway. Not worth it. Revisit only if few-shot examples push the system prompt past ~1,500 tokens and calls cluster in bursts (earnings nights); then add `cache_control={"type":"ephemeral"}` and check `usage.cache_read_input_tokens`.

## 7. Failure handling and fallback

Order of handling inside `summarise_event()`:

1. Cache hit: return it.
2. Budget guard: if today's tracked spend >= `summariser.daily_budget_usd` (default $0.50) or month spend >= `summariser.monthly_budget_usd` (default $8), skip the API and use the fallback. Spend is computed from `msg.usage` and the price table in config.
3. Circuit breaker: after 3 consecutive API failures, open for 5 minutes (fallback only), then half-open with one trial call.
4. Call Claude with SDK retries (2 retries, backoff, `retry-after` honoured), overall timeout 30s, wrapped in `asyncio.wait_for(..., 45)` as a hard stop.
5. Classify errors:
   - `EnforcedSpendLimitReachedError` (429, `enforced_spend_limit_reached`) or 400 with "You have reached your specified API usage limits": no retry, open breaker until the 1st of next month 00:00 UTC, log loudly once.
   - `AuthenticationError` / `PermissionDeniedError` / 402 billing: no retry, disable summariser until restart, log loudly.
   - `RateLimitError`, `OverloadedError` (529), `InternalServerError`, `APITimeoutError`, `APIConnectionError`: SDK already retried; count toward breaker, fallback now, mark for re-summarise later.
   - `BadRequestError`: our bug (schema, params). No retry, fallback, log request shape.
6. Fallback (`HeadlineFallbackSummariser`): reason = the headline of the highest ranked article in the cluster (most outlets, then most recent), trimmed to 25 words, `status="unsummarised"`, `cited_ids=[that id]`, `confidence="low"`. If there are no articles: `"No news found yet."` with `status="unsummarised"`. The alert ships immediately with this; the engine never holds an alert waiting for Claude (D-02 availability over latency).
7. Background re-try: a sweeper re-summarises `unsummarised` events from the last 2 hours once the breaker closes, and updates the stored event (the API stream emits an `event_updated`).

The alert pipeline should call the summariser with a short deadline (for example 8s). If it misses, ship the fallback first, then patch in the Claude summary when it arrives.

## 8. Cost estimate

Assumptions per call: system 450 + user template 100 + up to 8 articles at ~150 tokens = ~1,750 input tokens. Output ~120 tokens JSON with thinking off (`between_tools`, effort low).

| Scenario | Input cost | Output cost | Per call | Per month (20/day x 30 = 600 calls) |
|---|---|---|---|---|
| Sonnet 5.5, expected | 1,750 x $2/M = $0.0035 | 120 x $10/M = $0.0012 | ~$0.0047 | ~$2.82 |
| Sonnet 5.5, heavy (2,500 in, 400 out, retries +10%) | $0.0050 | $0.0040 | ~$0.0099 | ~$6.50 |
| Sonnet 5.5, if thinking left on at high effort (+~1,000 output tokens, estimate) | $0.0035 | $0.0112 | ~$0.015 | ~$9 |
| Haiku 5.5, expected | 1,750 x $0.10/M = $0.000175 | 120 x $0.50/M = $0.00006 | ~$0.00024 | ~$0.14 |

With ~$100 of credits, Sonnet 5.5 at the expected rate lasts roughly 35 months; at the worst case above, about 11 months. Re-summarise cap (3 per cluster per day) bounds the extra. Recommended default budget guard: $0.50 per day, $8 per month. Also set a Console spend limit (for example $10 per month) as a second, server side guard.

The thinking-on row is an estimate, not a doc figure. Measure real `usage.output_tokens` on the first live day and record it.

## 9. Should Claude classify borderline event types?

Context: D-07 judges news by type (earnings, CEO exit, lawsuit, takeover, government ban...). Rules (keyword and source based) will be ambiguous for some headlines ("NVDA shares slide as Commerce reviews chip rules").

Recommendation:
- Yes, but only for borderline candidates, and with Haiku 5.5 (`claude-haiku-5-5`), not Sonnet. It is a closed-set label task (pick one of ~10 types plus `other`, with a confidence), which a small model handles well, and it is ~20x cheaper.
- Trigger it only when the rule classifier's confidence is in a middle band AND the candidate already has either a price move >= the early bar (1.5%, D-08) or 2+ outlets. That keeps volume to maybe 20 to 60 calls a day.
- Input ~600 tokens (headline, snippet, source list), output ~40 tokens. Haiku 5.5: about $0.00008 per call, under $0.15 a month even at 60 a day. Same task on Sonnet 5.5: about $0.0016 per call, about $2.90 a month at 60 a day.
- Same structured output pattern, same fake-in-tests pattern, same breaker and budget guard. If Claude is unavailable, fall back to the rule label (never block).
- Batch API is 50% cheaper but asynchronous (minutes to hours), so it does not fit live alerts. It would suit nightly replay re-labelling (D-14).
- This is an addition to D-13 (which names Sonnet for summaries only). Treat as an orchestrator decision to log, ship behind `classifier.llm_enabled=false` by default, and turn on after a replay day shows it changes outcomes.

## 10. Config block (proposed)

```yaml
summariser:
  enabled: true                 # false, or no ANTHROPIC_API_KEY, uses headline fallback
  model: claude-sonnet-5-5
  effort: low
  max_tokens: 400
  timeout_s: 30
  pipeline_deadline_s: 8
  max_articles: 8
  max_words: 25
  daily_budget_usd: 0.50
  monthly_budget_usd: 8.00
  max_summaries_per_cluster_per_day: 3
  prices_per_mtok: {input: 2.0, output: 10.0}
classifier:
  llm_enabled: false
  model: claude-haiku-5-5
```

## 11. Open questions and things to verify on the first live run

1. Confirm `output_config` accepts `effort` and `format` together on `claude-sonnet-5-5` with `thinking: between_tools`.
2. Record real token counts per call and check the cost table.
3. Check that Danny's org is not in the low "Evaluation tier"; harmless at our volume, but log the `anthropic-ratelimit-*` headers once.
4. The SDK docs refer to the HTTP library as `httpx2`; confirm the import name in the installed `anthropic` 2.22.0 before using a `Timeout` object (a plain float timeout avoids the question).

## Sources

- Models overview: https://platform.claude.com/docs/en/about-claude/models/overview
- What's new in Claude Sonnet 5.5: https://platform.claude.com/docs/en/models/sonnet-5-5/whats-new-sonnet-5-5
- Pricing: https://platform.claude.com/docs/en/about-claude/pricing
- Structured outputs: https://platform.claude.com/docs/en/build-with-claude/structured-outputs
- Prompt caching: https://platform.claude.com/docs/en/build-with-claude/prompt-caching
- Errors and SDK error types: https://platform.claude.com/docs/en/api/errors
- Rate limits and spend caps: https://platform.claude.com/docs/en/api/rate-limits
- Python SDK: https://platform.claude.com/docs/de/cli-sdks-libraries/sdks/python (German page; English path blocked in fetch, content identical in code)
- PyPI anthropic package (version check via `pip index versions anthropic`): https://pypi.org/project/anthropic/

Blocked during research (not used): docs.claude.com models overview URL (permission timeout); direct curl to platform.claude.com (proxy 403). All facts above came from the platform.claude.com pages listed.
