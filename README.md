# NewsEngine

A filter for your attention: an engine that watches market prices and financial news in real time, works out which events matter to you, and only speaks up when something crosses your bar, with the price move and a one-line reason why.

Status: being built overnight by an orchestrated set of agents. Start here:

- [docs/VISION.md](docs/VISION.md): what we're building
- [docs/DECISIONS.md](docs/DECISIONS.md): every decision and why
- [docs/HANDOFF.md](docs/HANDOFF.md): paused state and how to resume
- [docs/PROGRESS.md](docs/PROGRESS.md): where the build is
- [docs/ORCHESTRATION.md](docs/ORCHESTRATION.md): how the agents work
- [research/](research/): research notes

## Developing

```
make install    # .venv with the package and dev tools (uv, pip fallback)
make check      # lint + typecheck + tests, fully offline
make check-all  # also run full-day replays, Mongo outage and 60-day retention simulations
```

Config lives in `config.toml`; secrets go in `.env` (copy `.env.example`).

## Replaying recorded days (D-14)

The engine records every provider response to `data/recordings/YYYY-MM-DD/`. Replays run
the real engine over a recorded day on simulated time (a full day in seconds), never call a
provider or Claude, and write `alerts.jsonl`, `report.md` and friends to `runs/`.

```
make replay-demo     # the recorded fixture day, scored against its labels
make compare-demo    # the same day at trigger 4% vs 3%, side by side

python -m newsengine replay --day 2026-12-17 --labels labels.yaml
python -m newsengine compare --days 2026-12-10..2026-12-17 --labels labels.yaml \
    --set price.trigger_pct=3          # or: compare base.toml trial.toml
```

`labels.yaml` is your list of what really mattered each day; see
`tests/fixtures/labels/fixture-day.yaml` for the format.

## Running

```
make demo       # keyless: replays the recorded fixture day at 60x on http://127.0.0.1:8787
make feed       # in a second terminal: live terminal feed of GET /stream (reconnects by itself)
make run        # the real engine (keys from .env)
```

Storage: with `MONGODB_URI` set in `.env` the engine keeps everything in MongoDB behind a
local SQLite outbox (a Mongo outage never blocks an alert); without it, it runs in memory.
`python -m newsengine db init` prepares the database. Local testing with the
`mongodb/mongodb-atlas-local` Docker image and Atlas setup: [docs/MONGO.md](docs/MONGO.md).

The API binds 127.0.0.1 only. `GET /stream` is a Server-Sent Events feed (resume with
`Last-Event-ID`); `make feed` is a client of it, like the future notch UI.

### Docker (build it on the laptop; the cloud build box cannot run Docker)

```
cp .env.example .env            # fill in the keys you have
docker compose up -d --build    # publishes 127.0.0.1:8787 on the host only (O-29)
curl http://127.0.0.1:8787/healthz
make feed                       # the feed runs on the host
make docker-lint                # static Dockerfile check (hadolint), no Docker needed
```

For a custom Compose port, set `NE_API__PORT` in `.env` so the port mapping, server and
healthcheck agree.

Inside the container the server listens on 0.0.0.0 (`serve --unsafe-bind`), but compose only
publishes it on the host's loopback, so nothing on your network can reach the unauthenticated
API. On Linux hosts make `./state` and `./data` writable by uid 10001 first.
