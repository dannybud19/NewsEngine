"""Two-config compare: "change 4% to 3%, replay, compare" (D-14). The grid sweep is cut (O-46).

Runs the same recorded days once per config, each on a fresh engine, and prints one
side-by-side table (one row per config) plus the config keys that differ:

```
| config | trigger_pct | alerts/day | interrupts/day | recall | precision | lead (min) | ...
|--------|-------------|------------|----------------|--------|-----------|------------|
| base   | 4.0         | 4.00       | 3.00           | 1.00   | 1.00      | 5.68       |
| trial  | 3.0         | 5.00       | 4.00           | 1.00   | 0.80      | 5.68       |
```

A config is a TOML file (missing keys take the defaults, like ``config.toml``), a
:class:`Settings`, or the base with dotted overrides (``price.trigger_pct=3``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from newsengine.config import SECRET_FIELDS, Settings
from newsengine.replay.labels import Label
from newsengine.replay.metrics import Metrics, fmt
from newsengine.replay.runner import (
    MultiRun,
    ReplaySettings,
    config_hash,
    run_days,
    settings_from_toml,
)

COLUMNS: tuple[tuple[str, str], ...] = (
    ("alerts_per_day", "alerts/day"),
    ("interrupts_per_day", "interrupts/day"),
    ("recall", "recall"),
    ("precision", "precision"),
    ("lead_time_median", "lead (min)"),
    ("duplicate_rate", "dup rate"),
    ("deferred", "deferred"),
    ("claude_calls", "Claude calls"),
)


@dataclass
class CompareRow:
    name: str
    config_hash: str
    metrics: Metrics
    days: list[str]
    misses: int


@dataclass
class CompareTable:
    rows: list[CompareRow]
    changed: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)

    def render(self) -> str:
        keys = list(self.changed)
        head = ["config", *keys, *(label for _, label in COLUMNS), "replay misses"]
        lines = [
            "| " + " | ".join(head) + " |",
            "|" + "|".join("---" for _ in head) + "|",
        ]
        for i, row in enumerate(self.rows):
            vals = [self.changed[k][min(i, 1)] for k in keys]
            mets = [getattr(row.metrics, attr) for attr, _ in COLUMNS]
            cells = [row.name, *(fmt(v) for v in vals), *(fmt(v) for v in mets), str(row.misses)]
            lines.append("| " + " | ".join(cells) + " |")
        return "\n".join(lines)

    def markdown(self) -> str:
        days = self.rows[0].days if self.rows else []
        out = [
            "# Config compare",
            "",
            f"Days: {', '.join(days)}",
        ]
        if self.skipped:
            out.append(f"Skipped (no recordings): {', '.join(self.skipped)}")
        out += ["", self.render(), ""]
        missing = [f"{r.name}={r.misses}" for r in self.rows if r.misses]
        if missing:
            out += [
                "WARNING: requests with no recording yet (replay misses): "
                + ", ".join(missing)
                + ". Those polls saw a 503, so the days have gaps.",
                "",
            ]
        if self.changed:
            out += ["## What changed", "", "| key | base | trial |", "|---|---|---|"]
            out += [f"| {k} | {fmt(a)} | {fmt(b)} |" for k, (a, b) in self.changed.items()]
            out.append("")
        out += ["Config hashes: " + ", ".join(f"{r.name}={r.config_hash}" for r in self.rows), ""]
        return "\n".join(out)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rows": [
                {
                    "name": r.name,
                    "config_hash": r.config_hash,
                    "days": r.days,
                    "replay_misses": r.misses,
                    "metrics": r.metrics.headline(),
                }
                for r in self.rows
            ],
            "changed": {k: list(v) for k, v in self.changed.items()},
            "skipped": self.skipped,
        }


# ------------------------------------------------------------------ configs
def load_config(path: Path) -> Settings:
    """A config file as the replay sees it: defaults < TOML, nothing from ``.env`` or the
    environment (``NE_*`` overrides are ignored), so base and trial are what the files say."""
    if not Path(path).is_file():
        raise FileNotFoundError(f"config not found: {path}")
    return settings_from_toml(Path(path))


def _coerce(raw: str) -> Any:
    low = raw.strip().lower()
    if low in ("true", "false"):
        return low == "true"
    for cast in (int, float):
        try:
            return cast(raw)
        except ValueError:
            pass
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def with_overrides(base: Settings, overrides: Mapping[str, Any] | Sequence[str]) -> Settings:
    """``base`` with dotted overrides, e.g. ``{"price.trigger_pct": 3.0}`` or
    ``["price.trigger_pct=3"]``."""
    pairs: dict[str, Any] = {}
    if isinstance(overrides, Mapping):
        pairs = dict(overrides)
    else:
        for item in overrides:
            key, sep, value = item.partition("=")
            if not sep:
                raise ValueError(f"override {item!r} must look like section.key=value")
            pairs[key.strip()] = _coerce(value)
    data = base.model_dump(mode="python", exclude=set(SECRET_FIELDS))
    for dotted, value in pairs.items():
        node = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                raise ValueError(f"unknown config section in {dotted!r}")
            node = node[part]
        if parts[-1] not in node:
            raise ValueError(f"unknown config key {dotted!r}")
        node[parts[-1]] = value
    return ReplaySettings(**data)


def _flat(d: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, Mapping):
            out.update(_flat(v, key + "."))
        else:
            out[key] = v
    return out


def config_diff(a: Settings, b: Settings) -> dict[str, tuple[Any, Any]]:
    """Dotted keys whose values differ (secrets excluded)."""
    fa = _flat(a.model_dump(mode="json", exclude=set(SECRET_FIELDS)))
    fb = _flat(b.model_dump(mode="json", exclude=set(SECRET_FIELDS)))
    return {k: (fa.get(k), fb.get(k)) for k in sorted(set(fa) | set(fb)) if fa.get(k) != fb.get(k)}


def _as_settings(cfg: Path | Settings) -> Settings:
    return cfg if isinstance(cfg, Settings) else load_config(cfg)


# ------------------------------------------------------------------ compare
async def compare(
    days: Sequence[tuple[str, Path]],
    base: Path | Settings,
    trial: Path | Settings,
    labels: Sequence[Label] | None,
    *,
    out_dir: Path | None = None,
    names: tuple[str, str] = ("base", "trial"),
) -> CompareTable:
    """Replay ``days`` once per config and tabulate. With ``out_dir`` each run folder goes
    in ``out_dir/<name>/`` and the table in ``compare.md`` / ``compare.json``."""
    cfgs = (_as_settings(base), _as_settings(trial))
    paths = (base if isinstance(base, Path) else None, trial if isinstance(trial, Path) else None)
    rows: list[CompareRow] = []
    skipped: list[str] = []
    for name, cfg, path in zip(names, cfgs, paths, strict=True):
        sub = Path(out_dir) / name if out_dir is not None else None
        multi: MultiRun = await run_days(days, cfg, sub, labels=labels, config_path=path)
        skipped = multi.skipped
        rows.append(
            CompareRow(
                name=name,
                config_hash=config_hash(multi.runs[0].settings),
                metrics=multi.metrics,
                days=[r.name for r in multi.runs],
                misses=sum(r.misses for r in multi.runs),
            )
        )
    table = CompareTable(rows=rows, changed=config_diff(*cfgs), skipped=skipped)
    if out_dir is not None:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "compare.md").write_text(table.markdown(), encoding="utf-8")
        (out / "compare.json").write_text(
            json.dumps(table.as_dict(), sort_keys=True, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
    return table
