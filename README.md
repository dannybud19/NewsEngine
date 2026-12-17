# NewsEngine

A filter for your attention: an engine that watches market prices and financial news in real time, works out which events matter to you, and only speaks up when something crosses your bar, with the price move and a one-line reason why.

Status: being built overnight by an orchestrated set of agents. Start here:

- [docs/VISION.md](docs/VISION.md): what we're building
- [docs/DECISIONS.md](docs/DECISIONS.md): every decision and why
- [docs/PROGRESS.md](docs/PROGRESS.md): where the build is
- [docs/ORCHESTRATION.md](docs/ORCHESTRATION.md): how the agents work
- [research/](research/): research notes

## Developing

```
make install    # .venv with the package and dev tools (uv, pip fallback)
make check      # lint + typecheck + tests, fully offline
```

Config lives in `config.toml`; secrets go in `.env` (copy `.env.example`).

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

Inside the container the server listens on 0.0.0.0 (`serve --unsafe-bind`), but compose only
publishes it on the host's loopback, so nothing on your network can reach the unauthenticated
API. On Linux hosts make `./state` and `./data` writable by uid 10001 first.
