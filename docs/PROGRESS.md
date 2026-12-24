# Progress

How the build got here. Where it stands today: [HANDOFF.md](HANDOFF.md).

## Phases

| # | Phase | Status |
|---|---|---|
| 0 | Repo bootstrap and decision log | done |
| 1 | Research swarm | done (9/9) + consultant review 1 answered (#10) |
| 2 | Research synthesis + architecture + phased build plan (consultant-checked) | done (reviews #10, #11 answered) |
| 3+ | Build phases P1, P2, P3/P4/P6a/P7, P5, P6b, P8a, P8b/P9a, P9b (docs/BUILD_PLAN.md) | P1-P7, P6b, P8a merged (#20: runnable engine + REST + demo); ALL CORE PHASES MERGED (P1-P9b, 1048 tests) |
| Hardening | H1 alert quality (#26), H2 runtime and ops (#25) | done, 21 Dec |
| Run 2 | Audit, council, packages P0 to P7 (O-80 to O-94, issue #28) | 24 Dec, see HANDOFF.md |

## Log

- 2026-12-17 02:05 UK: Danny said execute. Repo bootstrapped, check-ins scheduled every 30 min, research swarm starting.
- 02:10 UK: 9 research agents launched (issues #1 to #9). Waiting for results.
- 02:40 UK: all 9 research topics committed; consultant review 1 (#10) answered with O-22..O-33; planner starting architecture + build plan.
- 03:05 UK: plan revised after consultant review 2 (O-38..O-50). P1 PR #12 opened (75 tests green); reviewer requested changes (2 blocking); decisions O-51, O-52; builder fixing.
- 03:25 UK: P1 approved on re-review and merged (PR #12). P2 (market time, reliability kit, recording) started.
- 04:00 UK: P2 approved on re-review (2 blocking reliability bugs fixed) and merged (#13). P3 prices, P4 news, P7 summariser started in parallel worktrees.
- 04:25 UK: P4 (#15) and P3 (#16) approved after fix rounds and merged; main verified (make check: 375 passed). P5 classify+cluster and P6a price gates started in parallel.
- 05:10 UK: P7 (#14), P6a (#18), P5 (#17) approved after fix rounds and merged. main verified: 662 passed, 3 skipped (need the real MiniLM model). P6b news scoring started.
- 05:10-07:40 UK: paused on the 5-hour usage limit; resumed 07:42.
- 08:20 UK: P6b (#19) approved after 3 review rounds and merged. P8a engine runtime + REST started.
- 10:00 UK: P8a (#20) approved after 4 review rounds (Finnhub call counting, wake while offline, catch-up never blocks live alerts, gap news kept) and merged. `make demo` runs a recorded day end to end. P8b (SSE, feed, Docker) and P9a (replay) started.
- 10:45 UK: P8b (#21) approved first time (stress-tested stream: 450 resumes under load, no gaps or duplicates) and merged. P9a fixing metrics bug. P9b started.
- 11:10 UK: P9a (#22) approved after 3 rounds (metrics credit fix, strict labels, env isolation) and merged. Only P9b remains in the core build.
- 11:55 UK: P9b (#23) approved after 2 rounds and merged. Core MVP complete. Hardening started: H1 alert quality and H2 runtime/ops in parallel; consultant full-system review.
- 11:40 UK: Danny paused the run. Check-ins stopped; H1 and H2 told to stop at a clean checkpoint. Resume from docs/HANDOFF.md.
- 19:25 UK: Danny resumed. H1 (#26) and H2 (#25) builders continuing remaining items; check-ins restarted.
- 21 Dec 09:00 UK: Danny resumed and left for a flight ("keep building"). Devin had left PR #26 and #25 in a runaway review loop (14 and 11 rounds, +10.7k and +8k lines). Triage in fresh clones: H1 all 8 items done, no normal-operation bugs; H2 all 10 items done, one real blocker (fixture state dirs gitignored, make check failed on a clean clone), fixed. Devin's "D-24 owner ruling" (never made by Danny) relabelled O-77 and flagged.
- 21 Dec ~10:00 UK: H1 (#26) approved by a scoped final review (parity with main in normal operation; only O-71(f) changes a push) and merged. H2 under scoped final review; it conflicts with H1 in 9 files and will be merged with main next.
- 21 Dec ~10:50 UK: H2 (#25) merged after main (H1) was merged into it (9 conflicts; O-78/O-79 test rulings; merge review APPROVE, no test deleted or weakened). Main 1ccca3e verified on a clean clone: make check 4,034 passed / 43 skipped in 1m35s on 2 cores, make secrets clean, replay recall 1.00 and precision 1.00. Hardening complete. Deferred edge cases: issue #27.
- 24 Dec: autonomous run 2. Six audits and a two-member council, then packages P0 to P7. `make check` 4,034 passed at the start. Details in issue #28 and the pull requests.

## Settled earlier

- The eight defaults that waited for Danny, and O-77, were all confirmed on 21 Dec (D-25, D-26).
- The five manual go-live steps (keys by hand, `db init`, embedding fixtures, Docker, live checks) are replaced by `make setup`. On 24 Dec all 43 skipped tests passed against a real MongoDB 9 and the real MiniLM model. Atlas `$vectorSearch` was not tried.
- How H1 and H2 behave in detail (market-wide groups, after-hours reference, pairing of reports, recovery files, start without Mongo) was in the old handoff page: `git show ac0c6e0:docs/HANDOFF.md`. The rulings are O-71, O-76, O-77 to O-79.

## Known limits

Written down between 17 and 21 Dec, before run 2, which takes on some of them (O-80 to O-87).
"H1" is pull request #26. Rarer faults: issue #27.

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
- Both local files lost during a Mongo outage (PR #25 round 9): if `state/local.sqlite3` and the snapshot are both lost and Mongo is up at the next start with no row for an alert that was sent, nothing is left that knows it was sent, so that move is alerted again under a new id. Accepted as is; see docs/MONGO.md. Closing it would need a third durable record of delivery outside `state/`.
- One outage, then a reset, then both local files lost (the H2-1 reviewer's three-fault variant, PR #25 round 9): the first alert went out during the outage, Mongo came back and recorded the reset, the run died as the move crossed again and both files were lost. Mongo is up at the next start, but the second crossing is not alerted. With either file left it is. Left as it is.
- Live crossing after lost state (O-77, confirmed in D-26): with SQLite lost and Mongo down, a restart holds only the step on its first quote. If the move then climbs through a higher step that already alerted before the loss, it alerts again under a new id. Accepted, so that a move seen live always gets through.
