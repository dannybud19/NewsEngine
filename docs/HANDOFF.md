# Handoff: where the build is paused

**Status (21 Dec 2026): core MVP and hardening are both merged into main.** main is verified on a clean clone: `make check` 4,034 passed, 43 skipped (40 need real Mongo, 3 need MiniLM), about 1.5 min on 2 cores; replay recall and precision 1.00. Deferred edge cases and follow-ups: issue #27. No open PRs.

## Still waiting on Danny (yes/no)
The 8 defaults below, plus **O-77** (made by the Devin run, not confirmed by Danny): a price-only move already present on the very first quote, when the engine starts with no history and Mongo is down, is held rather than alerted. See docs/DECISIONS.md.

---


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

O-71(f) keeps every member in the stored group for cooldowns and restarts. A live group omits a peer whose individual push already covered that crossing in the same session, direction and arm. Only an individual `alert` event proves delivery. If its event history is unavailable after restart, the group keeps that peer. The crossing comparison handles a restart that loses the closing print when both closing prices were equal. An individual push can also arrive after the group, later in the same poll or in a later poll. The group still names that peer because waiting would delay the group and the individual push could fail. At wake only a selected digest item can cover the step. A shortened list explains the count, for example `Market-wide move (3 movers, 2 shown separately): MSFT +3.5%`. A company headline keeps its percentage even if another row replaces the group.

O-76 uses the previous close when no closing print is available. Losing the print at restart preserves the recovered ladder. A recovered group accepts a previous-close join when its leader also fell back. The digest uses the fallback observation even when its magnitude is smaller. If the event log is the only recovery source, it can still show the original sign until a new observation arrives. A same-rung change of reference alone emits no update.

O-64(c,d) pairs reports only within the same rendered digest or wake list. The stored stories, alerts, delivery stamps and digest rows retain each report's own evidence, tier and move. A pair shows both links and their moves under one ticker. Microsoft remains the acquirer and Nvidia the target in both voices. A report on its own keeps its original entry, including after a wake or restart.

Deal pairing requires clear buyer and target roles and matching numeric terms across title and snippet. Only date-context years are ignored. A second figure, even a repeat, or a one-sided numeric price keeps the rows separate. Missing article evidence also leaves both rows visible.

Earnings pairing requires one directly labelled EPS figure and one revenue figure with compatible periods and direction. The renderer checks that the articles were published within the configured maximum story window of each other. A lone pair can omit a quarter. With competing reports, the renderer checks each explicit fiscal quarter independently, so a Q2 report can appear beside a combined Q3 entry.

The SQLite file with suffix `.recovery` holds offline dedupe keys, group copies and future-URL rejects. One background worker opens, reads, maintains and closes this file independently of the alert outbox and event log. A separate task looks up older alerts for active stories in Mongo. Polls use the state currently in memory. Until recovery succeeds, a key or group available only from those reads has no effect. A late group cannot replace a newer live observation for the same member.

The news poller remembers rejected URLs immediately. A direct Mongo poller loads earlier sightings in the background. The writer merges delayed reads with new sightings and keeps the latest cumulative cursor while a write is pending. Shutdown drains the ordinary outbox without joining recovery tasks. Stopping before a save completes can lose sightings or leave offline dedupe keys for Mongo to rebuild. An explicit store flush waits for recovery work in maintenance and tests.

As on main, a SQLite outbox failure can leave an attempted alert or group update in memory. The ladder, story and hourly budget retain that attempt. A failed initial or composition write can therefore skip a push. Retrying that push can consume the slot needed for a later delivery after restart. A duplicate key refusal still drops the candidate before it enters the budget.

### Alert-quality follow-ups from baseline comparisons

- Both main and H1 can show two individual wake rows after a restart. A deferred 4.5% product story returns to flat and reaches 7.5% in the same direction. Recovery restores the higher rung on the original arm. When the story ages out of the 60-minute attachment window the unchanged price can produce a separate 7.5% price-only row.
- A deferred -4.5% story that reverses to +5.5% within one arm has the correct sign in alert views. As on main there is no same-rung update event. Losing both the snapshot and store brings back -4.5% from the event log alone.
- Conflicting prices written entirely in words can appear as one digest story. This grouping has no effect on confirmation or pushes.
- Investigate a failed sequence save after delivery. Fail the update recording Apple's sequence after its 15:03 push, flush and restart without a snapshot. Both main and H1 can repeat Apple in the 15:06 group because the stored sequence is null even though the event log contains the push. Both signs reproduce at the 4% trigger.
- Decide how to surface company news arriving after a market-wide push. During work hours the existing group can absorb even a confirmed takeover without showing its headline in a push or digest. When the CEO story arrives while the group is forming, watchlist order can decide whether it interrupts.
- With a 7% quiet-hours breakthrough, an Apple headline attached to a deferred 4.5% group can push at 7.5% and supersede the whole group, including Microsoft and Nvidia, in the wake digest.
- Check takeover wording where one source gives both the total and a per-share price, or rounds the valuation. A $500 billion headline and a snippet with $500 billion and $200 a share stay separate under the conservative price check.
- Investigate false NVDA takeover interrupts on chip or share purchase lists, two bids for Nvidia's networking division, and two headlines about Microsoft buying an Nvidia chip supplier. The existing classifier and singleton match can confirm a takeover of Nvidia even at flat prices.
- Check deal conflicts before enrichment attaches an article. A Microsoft $40 billion Nvidia bid and an Apple $70 billion bid can confirm one story through the enrichment callback.
- Distinguish current EPS from comparisons. A matching prior-year EPS or shared revenue can confirm stories with conflicting current EPS.
- Revisit the ordinary earnings splits for "total revenue was $35 billion", "EPS $0.81 for the quarter" and "EPS $0.81, revenue misses estimates". An EPS rise from $0.62 to $0.81 paired with revenue also stays split. Check adjusted EPS in longer clauses separately from direct "$0.81 adjusted EPS".
- Check explicit "net sales" and "earnings per share" wording alongside those direct EPS and revenue forms.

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
