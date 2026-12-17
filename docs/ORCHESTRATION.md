# How this repo is built (overnight, no human)

## Roles

| Role | Can write code? | Job |
|---|---|---|
| Orchestrator | No direct feature code | Plans phases, dispatches agents, makes and logs decisions (docs/DECISIONS.md), merges approved PRs |
| Consultant | No | Read-only cross-check of the orchestrator's decisions and plans. Posts objections; the orchestrator must answer each in writing before moving on |
| Researchers | Notes only | Write findings to `research/` and research issues |
| Planner | Plan docs only | Writes docs/ARCHITECTURE.md and docs/BUILD_PLAN.md (the per-phase plans, O-36); a separate docs/plans/phase-N.md only when a phase is split or changed |
| Builder (per phase) | Yes | Implements the plan on a branch, opens a PR with a plain what/why/how explanation |
| Reviewer (per phase) | No | Runs the full test suite, reviews the diff against the plan, approves or requests changes as a PR comment |

Planner, builder and reviewer are always different agents.

## Phase gate

1. Phase plan exists in docs/BUILD_PLAN.md (O-36)
2. Builder PR opened, CI-equivalent tests run locally (`pytest`)
3. Reviewer runs tests, reviews, verdict posted on the PR
4. Fix loop until APPROVE
5. Orchestrator merges into main, updates docs/PROGRESS.md
6. Next phase starts only after 1 to 5

## Rules

- Commit and push at every checkpoint. Small commits, so anything can be rolled back
- Never block on a human. If unclear, take the most reasonable reading, log it as an `O-xx` decision, continue
- No secrets in code. Keys only via `.env` / environment variables. `.env` is gitignored
- Cloud build box cannot open WebSockets or raw TCP to MongoDB: use fakes and recorded fixtures; real adapters must exist but be tested with mocks
- After the core MVP: hardening and tests only (D-22)
- Check-ins every 30 minutes resume from docs/PROGRESS.md
