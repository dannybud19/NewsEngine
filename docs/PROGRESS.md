# Progress

Resume point for every check-in. Newest status at the top of the log.

## Phases

| # | Phase | Status |
|---|---|---|
| 0 | Repo bootstrap and decision log | done |
| 1 | Research swarm | done (9/9) + consultant review 1 answered (#10) |
| 2 | Research synthesis + architecture + phased build plan (consultant-checked) | done (reviews #10, #11 answered) |
| 3+ | Build phases P1, P2, P3/P4/P6a/P7, P5, P6b, P8a, P8b/P9a, P9b (docs/BUILD_PLAN.md) | P1-P7, P6b, P8a merged (#20: runnable engine + REST + demo); ALL CORE PHASES MERGED (P1-P9b, 1048 tests) |
| last | Hardening and tests until Saturday | in progress (H1 alert quality, H2 runtime/ops) |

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
