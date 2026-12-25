# Handoff: where things stand

Updated 25 Dec 2026. This page is the current truth; how it got here is in
[PROGRESS.md](PROGRESS.md), and why is in [DECISIONS.md](DECISIONS.md) (later rows win).

## In short

The engine works against recordings and stand-ins. **It has never run with real keys, and never on
a Mac.** Going live is Danny's next step.

## Go live (Danny, on his Mac)

1. `git clone https://github.com/dannybud19/NewsEngine.git ~/NewsEngine && cd ~/NewsEngine`
2. `make install`
3. `make demo`, open <http://127.0.0.1:8787/ui/>, then Ctrl-C. Optional.
4. `make setup`. Only the free Alpaca pair is required. Say yes at the end to start it.
5. SwiftBar with the folder `scripts/mac`, for the menu bar. Optional.

What each key does, daily use and troubleshooting: [README.md](../README.md).

## Look at these on the first days

| Look at | Why |
|---|---|
| `make status` after a login, after a night with the lid shut, and after `make service` | The background service was only tested with a stand-in for macOS |
| Pre-market prices between 10:00 and 14:00 UK | Nobody could check whether Finnhub's free prices move then |
| The first alert with a Claude key | No successful Claude call was ever made from here |
| `make doctor`, the company feeds | The feed addresses could not all be opened from the build machine |
| Activity Monitor, after a day | Battery use was not measured on a Mac |

## This run (24 Dec 2026, issue #28)

Six audits, two council reports, then one package per area (O-80 to O-98).

| Package | What it brings | Pull request |
|---|---|---|
| P0 | Shared fields, exact sentences, 54 scenarios | #29, merged |
| P4 | Clean stop, host check, port and folder lock, price history | #30, merged |
| P5 | Rows in a local file when there is no Mongo address (O-88) | #31, merged |
| P6 | Web UI: terminal, digest, pill (O-89) | #32, merged |
| P3 | Catch-up after sleep (O-87) | #33, merged |
| P1 | News judgement (O-83, O-86) | #34, merged |
| P2 | Cause of a move, nothing vanishes, dead price (O-80 to O-85) | #36, merged |
| P7 | `setup`, `doctor`, `service`, menu bar script, these pages (O-90) | #35, merged |
| Final review | Real server through 12 pretend days, three rounds (issue #28). First start at any hour, alert decisions part 2, weekend news, menu bar, pill, README | #38 to #42, merged |
| Second opinion | A Claude check of unclear news, built and **off** (O-96) | #37, merged |
| Notch window | The pill at the camera, `make notch` (O-90) | #43 |
| Page v2 | The look of [DESIGN.md](DESIGN.md), the reason first, light and dark (O-99) | #44 |

Last checks on the merged code: `make check` 4,769 passed, 44 skipped (they need a real MongoDB or
MiniLM; earlier that day 43 of them passed against both); slow tests 1,116 passed, 3 known failures (scenarios 12, 44,
51); replay recall and precision 1.00.

`gh api repos/dannybud19/NewsEngine/pulls` shows what is still open.

## Questions for Danny

| Question | Until he answers |
|---|---|
| Is this MacBook open in front of him from 09:00 to 18:00? If the lid stays shut, almost everything becomes an evening digest | Hours stay as they are (D-17, D-25) |
| Rows in a local file while there is no Mongo address? (D-11, O-88) | Yes, and Mongo wins whenever the address is set |
| Should the hours follow the Mac's time zone, or cross midnight? | No. `make doctor` shows them in both zones |
| Switch on the second opinion from Claude? (D-13, O-96) | Off. `make score-news` with his key says whether it is worth it |
| Which MacBook and macOS version? | `make notch` works it out by itself. It helps when something looks wrong |

## Next

1. The pill at the notch is written but has never run on a Mac (PR #43). Danny runs `make notch`: it
   shows the pill or prints lines to send back. Then check by eye: the place, clicks, a film, the lid.
2. After two weeks of real days: `newsengine replay` with his own labels, then tune the bars (D-14).
3. Not now, and why: O-91. Rare faults: issue #27. Known limits: [README.md](../README.md), and in detail [PROGRESS.md](PROGRESS.md).

## If you continue this build

Rules: [ORCHESTRATION.md](ORCHESTRATION.md). `make check` and `make secrets` must pass before a
merge, and a separate reviewer approves. No real key may ever be in this public repository.
