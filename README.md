# NewsEngine

It watches five US stocks (NVDA, AAPL, MSFT, GOOGL, AMZN) and their news all day, and stays quiet.
When something big happens it shows the move and one line on why. The rest waits in a digest.

```
 prices ─┐
         ├─► NewsEngine ─► big and in work hours? ─► alert, once
 news  ──┘   (your Mac)    everything else        ─► digest, "while you were away"
```

It runs on your own computer, only for you. It gives no advice and places no trades.

## See it in 2 minutes

No keys and no accounts. You need [uv](https://docs.astral.sh/uv/) (`brew install uv`) or
Python 3.12 or newer.

```
git clone https://github.com/dannybud19/NewsEngine.git ~/NewsEngine
cd ~/NewsEngine
make install
make demo
```

Open <http://127.0.0.1:8787/ui/>. It replays an invented day at 60 times the speed. The first alert
(NVDA) comes after about half a minute, AMZN about a minute later. Ctrl-C stops it.

Keep the folder in your home folder. macOS does not let background programs read Desktop,
Documents or Downloads.

## Go live

```
make setup
```

That is the whole job. It asks for one key at a time, tests it, and saves it in `.env`, which only
you can read. Keys are not shown while you paste them. Enter skips a key or keeps the saved one, so
you can stop and run it again any time. At the end it checks everything and, on a Mac, offers to
start NewsEngine now and at every login.

| Key | Without it | Where |
|---|---|---|
| **Alpaca** (ID and secret) | **Required.** Price moves with no news behind them stay on hold | <https://app.alpaca.markets>, free, a paper account is enough |
| Name and email for the SEC | No company filings | Nothing to sign up for |
| Finnhub | One source less for prices and for news | <https://finnhub.io>, free |
| Claude | The reason is a headline, not a written sentence | <https://platform.claude.com>, paid, stops at $8 a month |
| Massive | One news source less | <https://massive.com>, free |
| MongoDB address | Nothing: alerts and news are kept in a file on your Mac | [docs/MONGO.md](docs/MONGO.md) |

Why Alpaca is required: NewsEngine measures a move from yesterday's close, and only Alpaca says
which day its closing price belongs to. Without that date, price alerts wait. In a test with a
pretend market and no Alpaca, a 7.5% move on the first day gave no alert at all. With Alpaca it
gave one after 2 minutes. News alerts do not wait.

> The background service and the menu bar script are tested with stand-ins only. **Nobody has run
> them on a real Mac yet.** If the service gives trouble, `make run` does the same job in a
> terminal window.

## Every day

| You want | Do |
|---|---|
| See everything | <http://127.0.0.1:8787/ui/> |
| Know that it is alive | `make status` |
| Check keys, feeds and disk | `make doctor` |
| Read the log | `make logs` |
| Stop it for good | `make service-off` |
| Restart it, or after a change in `.env` or `config.toml` | `make service` |
| Update it | `git pull && make install && make service` |

**When it may interrupt.** Monday to Friday, 09:00 to 18:00 London time. At most once an hour per
stock, twice an hour and six times a day in total. Moves of 7% or more and confirmed critical news
get through those limits. Everything else is in the digest at 09:00, or when you open the lid.

**What the reason line means**

| Text | Meaning |
|---|---|
| Likely cause: ... | A big event about this company, confirmed |
| Possible cause (1 outlet): ... | The same, but not confirmed yet |
| No clear cause yet. | There is news, but nothing that explains a move |
| No clear news yet. | No story at all |
| Market-wide ... | Several of your stocks moved together |

**In the menu bar** (Mac, optional). A web page only helps while you can see it. The menu bar script
shows a quiet dot, and the name of a stock you missed until you choose **Mark seen**.

1. `brew install --cask swiftbar`, then open SwiftBar.
2. When it asks for a plugin folder, choose `~/NewsEngine/scripts/mac`.

`●` nothing to see. `● 3` three quiet items. `○` prices are old or price alerts are on hold.
`AMZN ▼4.5%` an alert you have not seen. `NE off` the engine is not running. The menu bar and the
web page do not know what you read in the other one.

**A second opinion from Claude** (optional, off). The news rules are careful: on 72 headlines
written for this test (not real news), 9 in 10 of their alerts were right, but they missed about 6 in 10 big events. Those
stay quiet until the price moves. Claude can read the headlines the rules are unsure about. See
first whether that helps:

```
make score-news
```

It shows the cost (a few cents), asks before it spends, and ends with "Worth switching on" or
"Leave it off". To switch it on, set `enabled = true` under `[second_opinion]` in `config.toml`, then
`make service`. Expect about $0.40 a month, never more than $0.05 a day.

- It can find an event the rules missed. Two major newsrooms or the company's
  own newsroom must still report it. A press release elsewhere only reaches the digest.
- It can move an alert to the digest when it is only talk or about another company. It never hides anything.
- An alert waits 4 seconds at most for it. No answer means the rules decide.

**Change what matters.** Edit `config.toml`: the stocks, the 4% bar, the hours, the budget.

## When something is wrong

Start with `make doctor`. It says what to do in one sentence for each problem.

| You see | Do |
|---|---|
| "refused this (HTTP 401)" | The key is wrong or was replaced. Make a new one, then `make setup` |
| "Price alerts on hold" | The Alpaca key is missing or refused. Or it is a minute after the start: wait |
| "Another program uses port 8787" | Stop it, or add `NE_API__PORT=8788` to `.env`, then `make service`. The menu bar follows |
| "No module named newsengine" | Use the `make` commands, or `.venv/bin/newsengine` |
| `make status` says not running | `make logs` shows the reason on its last lines |
| Every price is old | Normal early and late in the day, when few people trade. In US market hours (14:30 to 21:00 UK): `make doctor` |
| Headlines instead of written reasons | No Claude key, no credit left, or the monthly budget is used up |

Keys live only in `.env`. They are never in git, in the log or in the service file. Everything the
engine remembers is in `state/`, and 14 days of raw answers are in `data/recordings/`.

## For developers

```
make check         # lint, types and tests, no internet needed
make check-all     # also the full-day simulations
make secrets       # no key may enter this public repository
make feed          # the live stream in a terminal
make replay-demo   # the recorded day, scored against its labels
make compare-demo  # the same day with the bar at 4% and at 3%
```

Replay a day of your own, with your own list of what mattered (format:
`tests/fixtures/labels/fixture-day.yaml`):

```
.venv/bin/newsengine replay --day 2026-12-17 --labels labels.yaml
.venv/bin/newsengine compare --days 2026-12-10..2026-12-17 --labels labels.yaml \
    --set price.trigger_pct=3
```

The API listens on 127.0.0.1 only and has no password. `GET /stream` sends events as they happen;
the full list is at <http://127.0.0.1:8787/docs>.

**Docker** is the way to a server later, not the daily way on a Mac. `docker compose up -d --build`
reads the same `.env` and publishes on 127.0.0.1 only. Set `NE_API__PORT` in `.env` for another
port. On Linux, make `./state` and `./data` writable by uid 10001 first.

| Read | For |
|---|---|
| [docs/HANDOFF.md](docs/HANDOFF.md) | Where things stand today |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Every decision and why. Later rows win |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How it works inside |
| [docs/PROGRESS.md](docs/PROGRESS.md) | How it got here |
| [docs/VISION.md](docs/VISION.md) | What it is for |
