# Handoff: where the build is paused

Paused by Danny on Thu 17 Dec 2026, 11:40 UK. Read this first when resuming.

## State

| Area | Status |
|---|---|
| Core MVP (P1 to P9b) | Merged into main. 1,048 passed, 43 skipped (40 need real Mongo, 3 need MiniLM) |
| H1 alert quality | PR #26 (`hardening-h1-alert-quality`), green (1,058 passed), not yet reviewed. Done: O-71(f) market-wide double alert (3% duplicate rate 0.20 to 0; none at 4%), O-76 after-hours from today's close (golden regenerated, changes explained in PR). Not started: O-64(c), O-64(d), O-60(a), O-60(b), O-74 T3 rule (allowed; derive "alerted" from alert rows, `Story.alerted_tier` is never set), restart dedupe keys |
| H2 runtime and ops | Draft PR #25 (`hardening-h2-runtime-ops`), green (1,048 passed). Done: faster fake-Mongo dedupe (outage test 98 s to 26 s). Not started: rest of test speed (`slow` marker, `make check-all`; `make check` still 6m22s), API before Mongo, O-72, O-64(e), O-71(g), review-3 items 1 to 5 |
| Scheduled check-ins | Stopped (none pending) |
| Consultant reviews | #10, #11 answered; #24 (full system) open, items fed into H1/H2 |

## Continuing on Devin

Paste `docs/devin/PROMPT.md` into a new Devin session. It is self-contained.

## How to resume

1. `gh api repos/dannybud19/NewsEngine/pulls` to see open PRs (H1 #26, H2 #25). Neither has been independently reviewed yet.
2. For each: finish the NOT STARTED items listed in its PR comment, then independent review (separate agent, `make check` + `make secrets` + merge-tree), fix loop, merge only on `VERDICT: APPROVE`.
3. Rules are unchanged: docs/ORCHESTRATION.md. Decisions: docs/DECISIONS.md (later rows win). Progress log: docs/PROGRESS.md.
4. If running overnight again: chain 30-minute check-ins with send_later.

## H1 scope (alert quality)

O-71(f) market-wide member double alert; O-76 after-hours measured from today's close; O-64(c) active/passive deal headlines merge; O-64(d) EPS vs revenue not split; O-60(a) remember future-dated rejects; O-60(b) EDGAR limiter per request; dedupe keys survive restart; O-74 T3 rule only if no forever field is dropped.

## H2 scope (runtime and ops)

API serves immediately while Mongo connects in background; `make check` back under 60 s (was 6m40s); O-72 (h) to (n); O-64(e) `make install`; O-71(g) `summaries.jsonl`; `/health` shows embedder, summariser breaker and fallback count, spend; Docker `ML=1` or loud warning; `host.docker.internal` docs; prune old recordings; EDGAR blocked with a clear message if `SEC_USER_AGENT` is the placeholder.

The API serves local state immediately. Mongo startup retries and close seeding share one `storage.init_timeout_s` budget (60 s by default). When it expires, polling and alerting start from the snapshot, recent SQLite alerts, event log and pending writes. With no local price history the first ongoing price-only step waits for reconciliation or a live reset. Only the step present on the first quote is held: a higher step, or the other side, seen being crossed live always alerts, with known or unknown history, also while the lower step is still held (O-77, Devin run round 10, not yet confirmed by Danny). Live means between two quotes of the same process run: while Mongo has not answered, the first quote of every run is judged again, so a move that climbed to a higher step while the engine was stopped is held at that step, not alerted. If local state was lost, that live crossing can repeat an alert sent before the loss; this is accepted. News always uses the usual gates. The outbox retries with backoff and reconciles Mongo history before draining. Check the store and pollers in `/health`. See [Mongo outage handling](MONGO.md) for details.

After merging, run `make check-all` for the golden replay, determinism, full fixture day and one-hour Mongo outage simulations in addition to the fast checks.

## Follow-ups (known limitations, not blocking)

1. Both local files lost during a Mongo outage (PR #25 round 9): if `state/local.sqlite3` and the snapshot are both lost and Mongo is up at the next start with no row for an alert that was sent, nothing is left that knows it was sent, so that move is alerted again under a new id. Accepted as is; see docs/MONGO.md. Closing it would need a third durable record of delivery outside `state/`.
2. One outage, then a reset, then both local files lost (the H2-1 reviewer's three-fault variant, PR #25 round 9): the first alert went out during the outage, Mongo came back and recorded the reset, the run died as the move crossed again and both files were lost. Mongo is up at the next start, but the second crossing is not alerted. With either file left it is. Left as it is for Danny to decide.
3. Live crossing after lost state (O-77, Devin run PR #25 round 10, NOT confirmed by Danny; flagged for his yes/no): with SQLite lost and Mongo down, a restart holds only the step on its first quote. If the move then climbs through a higher step that already alerted before the loss, it alerts again under a new id. Chosen by the Devin run so that a move seen live always gets through; Danny has not confirmed it.

## Waiting on Danny (yes/no)

1. O-47 + O-01: interrupts only Mon to Fri 09:00 to 18:00 UK; 18:00 to 21:00 UK US trading and after-hours earnings wait for the 09:00 digest (settings `quiet_breakthrough_pct`, `quiet_hours_breakthrough` exist)
2. O-33: confirmed critical news interrupts before the price moves
3. O-13/O-40/O-49: 1 per stock per hour, 2/hour, 6/day; 7%+ and critical always get through
4. O-46: Twelve Data cut, extended-hours prices may be yfinance only
5. O-16: earnings with a small move go to the digest only
6. O-40: no-news moves wait one confirm poll (2 to 3 min)
7. O-22: Mongo vector search used for dedupe (D-11)
8. O-74: summaries kept 6 months, not 3

## Danny's go-live steps (laptop)

1. Keys in `.env` (Finnhub, Alpaca, Anthropic, Massive), real `SEC_USER_AGENT` (name + email), `MONGODB_URI`
2. `python -m newsengine db init` once with a dbAdmin user; `pytest tests/contract -m mongo`
3. `scripts/gen_embedding_fixtures.py` then `pytest -m needs_model`
4. `docker compose up -d --build` (Compose 2.24+; `host.docker.internal` in the Mongo URI inside Docker)
5. Live checks: Finnhub during US pre-market (10:00 to 14:00 UK), first alert shows a real Claude one-liner, `/state` reference close dated yesterday, `/health` all providers healthy after 30 min, 2-minute Wi-Fi-off test
6. Try it offline any time: `make demo`, `python -m newsengine feed`, `make replay-demo`, `make compare-demo`
