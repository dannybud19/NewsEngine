# NewsEngine: hardening run (Devin coordinator prompt)

You are the COORDINATOR for finishing NewsEngine. Read this whole prompt before doing anything.

## 1. Project

- Repo: https://github.com/dannybud19/NewsEngine (default branch `main`). Python 3.12+, FastAPI, uv.
- What it is: an engine that watches market prices and financial news in real time for 5 US stocks (NVDA, AAPL, MSFT, GOOGL, AMZN), works out which events matter, and only speaks up past a bar, with the price move and a one-line Claude-written reason. Local REST API + SSE stream + terminal feed. MongoDB storage with a local SQLite outbox.
- Read first, in this order: `docs/HANDOFF.md`, `docs/ORCHESTRATION.md`, `docs/DECISIONS.md`, `docs/ARCHITECTURE.md`.
- `D-xx` rows in DECISIONS.md are the owner's (Danny's) decisions and are binding. `O-xx` rows were made during the build; where two rows conflict, the later row wins.

## 2. Current state

- Core engine, phases P1 to P9b: merged into `main`. 1,048 tests pass, 43 skipped (40 need a real MongoDB, 3 need the MiniLM model; both are expected to skip in a cloud VM).
- Only hardening remains. NO new features.
- Open PRs (neither has been independently reviewed yet):

### PR #26 `hardening-h1-alert-quality` (green, 1,058 tests)
Done:
- O-71(f): a ticker in a market-wide group no longer also gets its own same-step alert.
- O-76: after-hours moves measured from today's regular-session close (pre-market keeps previous close); golden replay output regenerated, changes explained in the PR.
Not started:
1. O-64(c): active and passive headlines for the same deal ("Microsoft to acquire Activision" / "Activision agrees to be acquired by Microsoft") merge into one story, without breaking the per-ticker target vs acquirer classification.
2. O-64(d): earnings headlines quoting EPS vs revenue figures must not be split by the money guard.
3. O-60(a): the news poller remembers URLs rejected for future timestamps (more than 5 min ahead) so a timezone bug never later surfaces as fresh breaking news.
4. O-60(b): the EDGAR rate limiter counts per HTTP request, not per poll.
5. O-74 T3 rule: non-alerted stories drop extra detail at the T3 retention tier. Derive "alerted" from alert rows (`Story.alerted_tier` is never set). URL, headline and the one-line summary are kept forever at every tier.
6. Dedupe keys of evicted still-open stories must survive an engine restart (persist them or rebuild from the store).

### PR #25 `hardening-h2-runtime-ops` (DRAFT, green, 1,048 tests)
Done:
- Faster fake-Mongo dedupe in tests (1-hour outage test 98 s to 26 s).
Not started, in this order:
1. Availability (D-02): engine start serves the API immediately from snapshot/in-memory state and connects to Mongo in the background; a hanging Mongo never delays serving (today it can wait up to 60 s).
2. Test speed: `make check` currently takes about 6 min 20 s. Get it under 60 s with fake clocks and smaller fixtures. Genuinely slow tests get a `slow` marker and run in a new `make check-all`. Never weaken a test.
3. `/health` shows: active embedder (MiniLM or hashing fallback), summariser circuit-breaker state, count of unsummarised fallbacks, Claude spend today.
4. Docker builds with `ML=1` by default, or logs a loud warning at start when the hashing fallback embedder is active.
5. Docs (docs/MONGO.md): inside Docker use `host.docker.internal` in MONGODB_URI; Atlas IP access list; free cluster pausing; Compose 2.24+ required.
6. Prune raw recordings older than a configurable age (default 14 days).
7. If `SEC_USER_AGENT` is still the placeholder, EDGAR does not poll and `/health` says why.
8. O-71(g): the live engine records the summaries it gets in `summaries.jsonl` (no secrets) so replays of real days reuse real summaries.
9. O-72: (h) silence harmless BrokenResourceError log noise on client disconnect; (i) a fresh `types=` stream without snapshot still gets a resumable id; (j) `limit=` honoured only in test mode; (k) feed backoff test and bad-JSON handling; (l) Docker healthcheck port from config; (m) hadolint optional with a clear message when absent; (n) alert payloads carry their `seq`.
10. O-64(e): `make install` works when `.venv` already exists.

## 3. Owner's open decisions

Danny has not yet answered these. Keep the CURRENT DEFAULTS unchanged and do not build around alternatives:
1. Interrupts only Mon to Fri 09:00 to 18:00 UK; outside goes to the digest (O-47, O-01). Settings `quiet_breakthrough_pct` and `quiet_hours_breakthrough` exist but stay at defaults.
2. Confirmed critical news interrupts before the price moves (O-33).
3. Caps: 1 per stock per hour, 2 per hour, 6 per day; moves of 7%+ and confirmed critical news always get through (O-13, O-40, O-49).
4. Twelve Data stays cut (O-46).
5. Earnings with a small move go to the digest only (O-16).
6. Price-only moves wait one confirm poll (O-40).
7. Mongo `$vectorSearch` used for dedupe candidates (O-22).
8. Summaries kept 6 months (O-74).
If any task would require changing one of these, stop that task and report it instead.

## 4. How to run it (roles)

Use managed Devins. Builders and reviewers are always different sessions. Only you (the coordinator) merge.

You may launch as many Devin bots and sub-agents as you judge useful (extra builders, testers, researchers, second reviewers), as long as the rules here hold. Whatever you launch, testing must actually work: every change runs `make check` and `make secrets` green, every fix has a test that fails without it, and `main` is re-tested after every merge. If tests are flaky, slow or broken, fixing that comes before anything else.

Step A. Launch two builder sessions in parallel, each with the Builder brief below:
- Builder H1: PR #26, items H1-1 to H1-6.
- Builder H2: PR #25, items H2-1 to H2-10. Mark PR #25 ready for review when done.

Step B. When a builder reports, launch a NEW reviewer session (never the builder) with the Reviewer brief for that PR.

Step C. If the verdict is CHANGES REQUESTED, send the numbered findings to the same builder, then send the PR back to the same reviewer. Repeat until VERDICT: APPROVE.

Step D. On APPROVE: confirm GitHub reports the PR mergeable, merge it (merge commit), then on `main` run `make check` once more. If main fails, fix it with a new builder + reviewer pair before anything else.

Step E. After both PRs are merged: add a line per merge to `docs/PROGRESS.md`, update `docs/HANDOFF.md` (state = hardening done), and report: what merged, final test count and `make check` time, anything not done and why.

If H1 and H2 conflict (both touch shared files), merge whichever is approved first, then have the other builder merge `main` into its branch and re-run its review.

Give each child session an ACU limit. If a fix loop on one PR exceeds 3 rounds, stop and report instead of continuing.

### Models (Devin Ultra: Fable and Astra)

Where you can choose the model per session, play to each one's strengths:
- **Coordinator: Astra.** Strong at subagent coordination and fast. It runs the loop, tracks state, dispatches and merges.
- **Reviewers: Fable.** The most careful reasoner and editor. It hunts for subtle bugs, checks tests are real, and writes the verdicts. For PR #26 (alert logic) and H2 item 1 (startup availability), use a second, independent reviewer on the other model and merge only if both approve.
- **Builders: either.** Astra for well-specified mechanical items (O-72, docs, make targets, test speed). Fable for items with subtle logic (H1-1, H1-2, H1-5, H1-6, H2-1).
- **When stuck:** if a builder fails the same review twice, hand the item to the other model with both review comments attached.

Both are frontier models and Fable in particular can use a lot of tokens, so keep the ACU limits per child and prefer focused briefs over open-ended ones.

### Builder brief
You build one PR. Work only on its branch. First `git fetch origin && git merge origin/main`. Fix each assigned item with a regression test that fails before the fix. Small commits, push often. Run `make check` and `make secrets` before reporting; both must pass. If the replay golden output changes, explain every changed line in the PR. Update the PR body: What was fixed (each item) / Why (decision IDs) / Tests / make check result. Report: items done, items not done, test count. Never merge.

### Reviewer brief
You review one PR. You did not write it. Do not edit code, commit, push or merge. Run `make check` and `make secrets`, and check the branch merges cleanly with `main`. Confirm every listed item is really fixed, has a real test, and no existing test was weakened or deleted. Write ad-hoc scripts to try to break each change (edge cases, restarts, offline, DST weeks, duplicate alerts). Check no new features were added. Post one PR comment starting exactly with `VERDICT: APPROVE` or `VERDICT: CHANGES REQUESTED`, then results, then numbered findings marked blocking or non-blocking with file:line. Block only on real bugs, missing tests or weakened tests.

## 5. Rules for everyone

- Hardening only. No new features, no new providers, no UI.
- Never commit secrets. Keys only via `.env` (gitignored). `make secrets` must pass.
- Tests run offline: no real network, no real Claude API, no real Mongo (those tests skip without `MONGODB_URI`).
- Code rules from earlier phases still apply: no wall-clock calls in core code (use the injected Clock), API bound to 127.0.0.1 only.
- No em dashes in docs, comments or PR text.
- Do not change the owner's defaults listed in section 3.

## 6. Out of scope for Devin (Danny does these on his laptop)

Adding real API keys, running `python -m newsengine db init` with a dbAdmin user, `pytest tests/contract -m mongo`, generating MiniLM fixtures, `docker compose up -d --build`, and live-market checks. They are listed in `docs/HANDOFF.md`.
