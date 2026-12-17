# MongoDB: set up, test locally, run (Phase 9b)

NewsEngine runs fine with no database at all (in-memory store + `state/last_known.json` +
the SQLite event log). Set `MONGODB_URI` and it keeps everything in MongoDB too, with the
retention tiers of D-12. This page is the how-to for Danny's laptop.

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
| `auto` | empty | in-memory |
| `memory` | anything | in-memory |
| `mongo` | empty | refuses to start, with a message |

`python -m newsengine check-config` prints `"store": "mongo"` or `"memory"` so you can see
which one you will get. The URI itself is never printed or logged.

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

## 2. Atlas (the real thing)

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
- A row Mongo refuses for a reason other than an outage (a validator, a bug) moves to the
  `outbox_dead` table in `state/local.sqlite3` so it never blocks the queue. `/health`
  shows `dead_letters`; inspect with
  `sqlite3 state/local.sqlite3 'select op, error from outbox_dead'`.
