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
