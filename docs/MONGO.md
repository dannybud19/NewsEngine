# MongoDB: set up, test locally, run (Phase 9b)

NewsEngine runs fine with no database at all: with `MONGODB_URI` empty it keeps its rows in one
local file, `state/rows.sqlite3`. Set `MONGODB_URI` and it keeps everything in MongoDB instead.
The retention tiers of D-12 apply either way. This page is the how-to for Danny's laptop.

## Without Mongo: the local file

- Stories, articles, alerts, digests, ticks and bars are saved within moments of being made, so
  a restart, a crash or a `kill -9` keeps them and a story already pushed is not pushed again.
- **Rows are not copied to Mongo later.** If you set `MONGODB_URI` one day, Mongo starts empty
  and the local file is left where it is, unused. Empty the setting again and the engine goes
  back to the file as it was.
- If only `rows.sqlite3` cannot be written, prices, news and alerts go on. `/health` shows
  `store.ok: false` with the error and how many rows wait. They are written once it works.
- **A full disk is different: polling and alerts can stop** until there is space again. The
  engine also needs `state/local.sqlite3` on that disk, for its call counts and event log.
- A damaged file is renamed to `rows.sqlite3.damaged-1` and a new one is started with every row
  that could still be read. The log says `store.file_set_aside`. One bad row is just skipped.
- A damaged `state/local.sqlite3` is renamed in the same way, with or without Mongo. The new one
  starts every count at 0: today's provider calls, and what Claude has cost today **and this
  month**. So the $8 monthly cap starts again from $0. The $0.50 daily cap still applies, also
  from $0. The log says `localdb.file_set_aside`.
- Size: about 100 MB after 90 days at 300 articles a day (simulated), then about 20 MB a month,
  because links, headlines and one-line summaries are kept for good (D-12). It is safe to
  delete the file while the engine is stopped; you lose the history in it.
- `/health` says which store is in use: `local_file`, `mongo`, `mongo_degraded` or `memory`.

## How it fits together

```
 engine write ---> hot store (memory, last 72 h) ---> answers reads at once
             \---> state/local.sqlite3  outbox  ---> drainer task ---> MongoDB
                                                    (in order, retries with backoff)
 Mongo down?  writes keep landing in the outbox, alerts keep flowing,
              /health shows store.mode = "mongo_degraded" and the outbox depth,
              the bus gets one "store_degraded" and later one "store_recovered" event
```

| `storage.backend` (config.toml) | `MONGODB_URI` | store used |
|---|---|---|
| `auto` (default) | set | MongoDB behind the SQLite outbox |
| `auto` | empty | the local file `state/rows.sqlite3` |
| `memory` | anything | memory only; a restart brings back alerts and prices, not stories |
| `mongo` | empty | refuses to start, with a message |

`python -m newsengine check-config` prints `"store": "mongo"` or `"memory"` so you can see
which one you will get ("memory" there means "no Mongo", so the local file too). The URI itself
is never printed or logged.

## Users and roles

Two jobs, two sets of rights. The engine never needs admin rights.

| who | does what | Atlas built-in role (Database Access) |
|---|---|---|
| `db init` (once, and after an upgrade that adds indexes) | creates collections, the time series, `$jsonSchema` validators (`collMod`), indexes, the vector search index | `dbAdmin` + `readWrite` on `newsengine` (or "Atlas admin") |
| the engine (`make run`) | reads and writes documents; at start only lists collections and indexes | `readWrite` on `newsengine` ("Read and write to any database" also works) |

If `db init` was never run, the engine still starts: it logs `mongo.setup_missing` with what
is missing (and the unique dedupe index is then absent, so run `db init`). If the engine's
user loses its rights, or Atlas says the free cluster is over its space quota, draining
pauses: rows stay in the outbox, `/health` shows `mongo_degraded` with the error, and the
queue drains by itself once the cause is fixed.

## 1. Test locally with Docker (about 10 minutes)

The `mongodb/mongodb-atlas-local` image is a real `mongod` plus the Atlas Search process, so
even `$vectorSearch` works on the laptop.

```
docker run -d --name ne-mongo -p 27017:27017 mongodb/mongodb-atlas-local
# wait until it is healthy (about 20 s)
docker ps --filter name=ne-mongo

export MONGODB_URI="mongodb://localhost:27017/?directConnection=true"
python -m newsengine db init                 # collections, validators, indexes, time series
python -m newsengine db init --vector-index  # also creates the articles_embedding index
pytest tests/contract -m mongo               # the whole Store contract on the real server
```

The contract run creates a fresh database per test (`ne_contract_<random>`) and drops it
afterwards. Expect the same tests to pass as for the in-memory store; if one fails only on
`mongo`, that is a real difference between the fake client and the server, worth a GitHub
issue.

Then run the engine against it:

```
echo 'MONGODB_URI=mongodb://localhost:27017/?directConnection=true' >> .env
make run
curl -s localhost:8787/health | python -m json.tool   # "store": {"mode": "mongo", ...}
```

Try the outage path by hand: `docker stop ne-mongo`, watch `/health` go to
`mongo_degraded` with a growing `outbox_depth` while `/state` and `/alerts` keep answering,
then `docker start ne-mongo` and watch the depth drain to 0.

### Engine inside Docker

Use Docker Compose 2.24+ for the optional `env_file.required` setting. Inside the engine
container, `localhost` points to the container itself. For MongoDB published on the laptop,
set this in the engine's `.env` on Docker Desktop (keep the localhost URI for host commands).

```
MONGODB_URI=mongodb://host.docker.internal:27017/?directConnection=true
```

On native Linux, add `host.docker.internal:host-gateway` under the service's `extra_hosts`
if Docker does not resolve the hostname.

## 2. Atlas (the real thing)

In Atlas Network Access, check the **IP Access List** for the laptop's current public IP,
including after a VPN or network change. Atlas can pause an idle free cluster. If it is
paused, resume it in Atlas and wait for it to become available before running setup.

1. Atlas: create a database user and add your laptop's IP to the access list.
2. Put the `mongodb+srv://...` string in `.env` as `MONGODB_URI` (never in config.toml).
3. `python -m newsengine db init`
4. Vector index (uses 1 of the 3 search index slots on a free M0 cluster):
   `python -m newsengine db init --vector-index`, or `python scripts/create_vector_index.py
   --print` and paste the JSON into Atlas UI > Search > Create index > Vector Search, on
   `newsengine.articles`, name `articles_embedding`.
5. `MONGODB_URI=... pytest tests/contract -m mongo` once against Atlas too (it uses and drops
   throwaway databases).

Until the vector index is ready, `similar()` loads the recent embeddings for that ticker and
ranks them in Python; results are the same, just computed locally.

## What is stored, and for how long (D-12)

| collection | lifetime |
|---|---|
| `price_ticks` (time series) | 14 days (server TTL) |
| `price_bars` | 1m 14 d, 5m 31 d, 1h 92 d, 1d forever (per-bar `expire_at`) |
| `articles`, `stories`, `alerts` | forever, compacted T0..T5; URL, headline and one-liner never removed (schema validator) |
| `digests` | 12 months |
| `retention_runs` | 90 days |

The retention job runs at start and every 15 minutes (`[retention] interval_min`).

## Good to know

- Mongo keeps times to the millisecond; microseconds are dropped on the way in.
- Writes never wait on Mongo; a Mongo call is capped at `storage.remote_timeout_s` (5 s) and
  only the drainer, retention and history reads (older than `storage.hot_window_h`, 72 h)
  ever make one.
- Errors about the whole cluster or user (Unauthorized, authentication, space quota,
  shutting down, or several refused rows in a row) pause draining and keep every row.
- A row Mongo refuses on its own (a validator, a bug) moves to the `outbox_dead` table in
  `state/local.sqlite3` so it never blocks the queue. `/health` shows `dead_letters`;
  inspect with `sqlite3 state/local.sqlite3 'select op, error from outbox_dead'`, fix the
  cause, then `python -m newsengine db replay-dead` puts them back in the queue.
- The API serves local data immediately. Mongo retries, loading the last 72 h and seeding
  closes share one startup budget, `storage.init_timeout_s` (60 s by default). If Mongo
  is still unavailable, polling and alerts start with the snapshot, local event log,
  recent SQLite alert rows and pending writes. Check the store and pollers in `/health`.
- With no local price history, the first dated move may already have alerted. While
  Mongo is down, the engine holds that price-only step until a live reset or
  reconciliation (a change of sign alone is not a reset, as in normal running). `/health` lists it under `held_moves` (ticker and signed ladder step)
  and the log has `engine.initial_move_held`. The hold is saved in `state/local.sqlite3`,
  so restarts during the outage keep it. Only the step present on the first quote is held: a higher step, or the other side, seen being crossed live always alerts, with known or unknown history, also while the lower step is still held (O-77, Devin run round 10, not yet confirmed by Danny). Live means between two quotes of the same process run: while Mongo has not answered, the first quote of every run is judged again, so a move that climbed to a higher step while the engine was stopped is held at that step, not alerted. If local state was lost, that live crossing can repeat an alert sent before the loss; this is accepted. News always uses the usual gates. An alert made before Mongo history is read gets its own key (a raised
  re-arm counter), so it is stored next to any earlier alert, never over it. A step
  that the SQLite alert cache shows as already sent stays sent until the move really
  drops under the re-arm level; a drop seen during the outage is saved in SQLite and
  still counts after Mongo history is read (O-77 for the hold, made by the Devin run and not yet confirmed by Danny). When
  Mongo returns with the alert for a held move, the hold ends. When it returns without
  one, the hold stays in `held_moves` until a live quote under the re-arm level: the
  alert may have been sent by a run whose local files are gone. A price only resets
  steps that fired before its own date, so a snapshot or stale price never re-arms a
  later alert, and a Mongo row from before a reset does not end the hold. An alert that the snapshot, event log or SQLite cache
  knows and Mongo lacks is queued for Mongo at start and on recovery. If
  `state/local.sqlite3` itself is lost during the outage, the new file cannot vouch for
  what was sent, so every ticker starts with unknown history again even when the
  snapshot survived: a standing move is held and a new crossing gets a new key. Delivered
  and held state is put together in one place at every start and recovery: delivered
  steps are the union of the snapshot, event log, SQLite cache and Mongo, and a hold is
  the highest level that SQLite or the snapshot's copy has, so a missing source never
  lowers one. A reset saved in SQLite still ends an older copy of a hold. History is
  known when Mongo answers or the SQLite file has seen Mongo history; a missing
  snapshot alone changes nothing, and a step above every delivered one alerts as usual.
  Every alert kind (price steps, market-wide groups, news) goes through that one place.
  A market-wide alert records, for each member, the re-arm counter and the time that
  member joined, so a restart or a recovery restores each member's step exactly and the
  group is not alerted again. Once Mongo has answered, history is known for every
  ticker, even before the first quote, so a move that starts afterwards alerts as usual.
  A reset counts only when its quote is dated strictly after the alert. An alert row in
  Mongo is updated only by the alert that made it (same id and creation time); an
  alert made again under the same id by a run that lost its history leaves the row as
  it is. Each row of the local alert cache is marked once Mongo has it or an outbox row
  carries it there. Unmarked rows are handed to the outbox in pages until none is left,
  however many and however old, and nothing is trimmed or evicted while one is unmarked.
  The start loads only the hot window of the cache, so it stays quick with a large
  cache (D-02). The outbox is read the same way at the start: pending writes are
  replayed in pages, and old cached alerts on their way to Mongo are left in the outbox
  to drain in their turn. A hold covers only the step present on the first
  quote of a run with unknown history (Mongo has not answered since the start and the
  SQLite file cannot vouch). A higher step, or one on the other side, that the engine
  sees being crossed between two live quotes always alerts under its own id, with known
  or unknown history, and the hold on the first step stays in `/health` `held_moves`
  until a live reset or a delivered step that covers it: once Mongo has answered, a
  step delivered on the same side at or above the hold ends it after that poll, whether
  Mongo came back before or after the crossing. A step on the other side never ends it.
  A step first seen on the first quote of a run is not a live crossing, also after
  several degraded starts and above a held or recorded lower step: it is held. If the local state was lost, that
  crossing can repeat an alert sent before the loss (O-77: made by the Devin run, not yet confirmed by Danny); it
  is not suppressed. A move that already stands at a step on the first quote is held
  at that step and not alerted, and a step that the snapshot, SQLite or Mongo has as
  delivered is never alerted again. State written by `main` is read as main wrote it:
  its `gates:arms` record counts resets without dating them, and its market-wide rows
  carry no member counters, so a member's step goes on the counter its earlier rows had
  reached and a higher counter means a recorded reset that re-arms it
  (`tests/fixtures/main_state`, made by `scripts/gen_main_state_fixtures.py` running
  main's code). A member of a market-wide row made
  before members were dated is dated when another member joins later, so a reset it
  had before that join still counts after a restart; a recorded reset ends such a
  member's step once, however many starts read it. The
  re-arm counters kept in Mongo carry the date of each ticker's last reset, so a
  restart that lost SQLite but kept a snapshot still knows the reset and alerts the
  next crossing. A market-wide row written before members were dated restores every
  member without a dated join as delivered. When copies of one alert disagree (outbox,
  cache, Mongo), the members and their joins are the union of all copies. Known
  limitation, accepted: if SQLite and the snapshot are both lost during an outage and
  Mongo is up at the next start with no row for an alert that was sent, nothing is left
  that knows it was sent, so that move is alerted again under a new id. Two more
  starts are treated the same way on purpose, because the file cannot prove what was
  sent: the first start after upgrading from a version without the history mark, if
  Mongo is down at that moment, and a restart during an outage after the session day
  has changed. Both clear on the first start or recovery that reaches Mongo, except for
  a move already standing with no Mongo row, which waits for a live reset (O-77). A
  first quote under the first step but at or over the re-arm level holds the first
  step, since such a move has not reset. A failed
  or timed-out seed query does not extend the startup budget. The outbox
  retries with backoff. On recovery it merges prices, watermarks and alert history,
  rebuilds the gates and checks pending digest items before draining queued writes.
- A missing or failing vector index is checked again every 10 minutes, so creating it
  while the engine runs is picked up without a restart.
