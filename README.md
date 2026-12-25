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
gave one after 2 minutes.

**You can start it at any hour.** It asks Alpaca for the last closing price at once, also at night
and at the weekend. Until that close is confirmed, price moves wait, with or without news behind
them, and the page says "Price alerts on hold". Big confirmed news about a company still gets through.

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
| Restart it, or after a change in `.env` | `make service` |
| Update it | `git pull && make install && make service` |

**When it may interrupt.** Monday to Friday, 09:00 to 18:00 London time. At most once an hour per
stock, twice an hour and six times a day in total. Moves of 7% or more and confirmed critical news
get through those limits. Everything else is in the digest at 09:00, or when you open the lid.

**What the reason line means**

| Text | Meaning |
|---|---|
| Likely cause: ... | A type of event that often moves a price, confirmed. Not proof that it did |
| Possible cause (1 outlet): ... | The same, not confirmed yet. It can be something ordinary |
| No clear cause yet. | There is news, but nothing that explains a move |
| No clear news yet. | No story was found for this move. Open the page: an older one may be there |
| Market-wide ... | Several of your stocks moved together |

**In the menu bar** (Mac, optional). A web page only helps while you can see it. The menu bar script
shows a quiet dot, and the name of a stock you missed until you choose **Mark seen**.

1. `brew install --cask swiftbar`, then open SwiftBar.
2. When it asks for a plugin folder, choose `~/NewsEngine/scripts/mac`.

`●` nothing to see. `● 3` three quiet items. `○` prices are old or price alerts are on hold.
`AMZN ▼4.5%` an alert you have not seen; `NVDA +2 up to ▼4.6%` three stocks at once. `NE off` the engine is not running. The menu bar and the
web page do not know what you read in the other one.

**At the notch** (Mac, optional). The pill from the web page, around the camera of your MacBook and
above every window. It opens for a big alert, leaves a mark if you missed it, and shows the digest
when you click it. It never takes the keyboard, and clicks beside it go to the app below.

```
make notch
```

This builds a small app in `~/Applications` with Apple's command line tools (macOS 12 or newer) and
starts it now and at every login. Right-click the pill to hide it for an hour or to quit.
macOS may tell you once that a background item was added: that is this app. `make notch-off` removes
it, also when you cannot see the pill. After an update or another port, run `make notch` again.

> **It has never run on a Mac.** If the build fails, it prints the first errors: send those lines
> to Claude. Nothing else on your Mac changes then.

- It hides while a full-screen app keeps the display awake: a film, a game, a presentation. The mark
  is there afterwards.
- **It can be seen when you share your screen.** We found no supported way for an app to notice
  that. Hide it first.
- It covers a little of the menu bar on both sides of the camera, more while it shows a missed
  alert. You cannot click a menu bar icon under it: hide the pill for that.
- It stays on the MacBook's own screen. With the lid shut it moves to your monitor. There, and on a
  MacBook Pro that has Apple's own Dynamic Island, it floats just below the menu bar.

**A second opinion from Claude** (optional, off). The news rules are careful: on 72 headlines
written for this test (not real news), 9 in 10 of their alerts were right, but they missed about 6 in 10 big events. Those
stay quiet until the price moves. Claude can read the headlines the rules are unsure about. See
first whether that helps:

```
make score-news
```

It shows the cost (a few cents), asks before it spends, and ends with "Worth switching on" or
"Leave it off". To switch it on, put
`NE_SECOND_OPINION__ENABLED=true` in `.env`, then run `make service`. Expect about $0.40 a month, never more than $0.05 a day.

- It can find an event the rules missed. Two major newsrooms or the company's
  own newsroom must still report it. A press release elsewhere only reaches the digest.
- It can move an alert to the digest when it is only talk or about another company. It never hides anything.
- An alert waits 4 seconds at most for it. No answer means the rules decide.

**Change what matters.** Put it in `.env`, then run `make service`. Do not edit `config.toml`: it
comes with each update, and `git pull` stops when both of you changed it. For example:

```
NE_PRICE__TRIGGER_PCT=5
NE_QUIET_HOURS__START=10:00
NE_QUIET_HOURS__END=17:00
NE_SUMMARISER__MONTHLY_BUDGET_USD=5
```

Any value works like this: `NE_`, the section, two underscores, the name. The stocks are one long
line, `NE_TICKERS=[{"symbol":"TSLA","company":"Tesla, Inc.","cik":"0001318605","aliases":["Tesla"]}]`,
and it replaces all five, so name every stock you want.

## When something is wrong

Start with `make doctor`. It says what to do in one sentence for each problem.

| You see | Do |
|---|---|
| "refused this (HTTP 401)" | The key is wrong or was replaced. Make a new one, then `make setup` |
| "Price alerts on hold" | Yesterday's close is not confirmed. `make doctor` tests the Alpaca key and shows the day of the close |
| "Another program uses port 8787" | Stop it, or add `NE_API__PORT=8788` to `.env`, then `make service`, and `make notch` if you use it. The menu bar follows |
| "No module named newsengine" | Use the `make` commands, or `.venv/bin/newsengine` |
| `make status` says not running | `make logs` shows the reason on its last lines |
| Every price is old | Normal early and late in the day, when few people trade. In US market hours (14:30 to 21:00 UK): `make doctor` |
| Headlines instead of written reasons | No Claude key, no credit left, or the monthly budget is used up |

## Known limits

- It has never run on a real Mac, with real keys, or against the live services.
- One newsroom alone can give a "possible cause" that has nothing to do with the move.
- Some real news is missed or filed low when the wording is unusual or hedged ("nears a deal"), and
  some small news is tagged as something bigger.
- Before the US market opens (09:00 to 14:30 UK in winter), free prices can be minutes old. The page
  can then say "prices old".
- With the lid shut nothing is sent. What happened is in the digest when you open it.
- The hours follow London, also when you travel. `make doctor` shows them in your own time.
- The web page, the pill at the notch and the menu bar do not share what you have read.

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
the full list is at the top of `src/newsengine/api/routes.py`.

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
