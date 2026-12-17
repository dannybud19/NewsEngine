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
