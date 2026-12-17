"""One fixture-day replay shared by the replay tests that only read its outputs (each full
replay takes several seconds of real time)."""

from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from newsengine.replay.labels import load_labels
from newsengine.replay.runner import RunResult, run_replay
from tests.conftest import REPO_ROOT
from tests.fakes import fixture_day

FIXTURE_DIR = fixture_day.FIXTURE_DIR
LABELS = REPO_ROOT / "tests" / "fixtures" / "labels" / "fixture-day.yaml"
GOLDEN = REPO_ROOT / "tests" / "fixtures" / "golden" / "alerts.jsonl"
CONFIG_TOML = "[price]\ntrigger_pct = 4.0\n"


@dataclass
class TimedRun:
    result: RunResult
    out: Path
    config_path: Path
    seconds: float


_CACHED: TimedRun | None = None


async def fixture_run(out: Path | None = None, *, fresh: bool = False) -> TimedRun:
    """Replay the fixture day with the P8a test settings, writing a run folder."""
    global _CACHED
    if _CACHED is not None and not fresh and out is None:
        return _CACHED
    root = Path(tempfile.mkdtemp(prefix="ne-replay-"))
    cfg = root / "config.toml"
    cfg.write_text(CONFIG_TOML, encoding="utf-8")
    t = time.perf_counter()
    result = await run_replay(
        None,
        FIXTURE_DIR,
        fixture_day.settings(),
        out or root / "run",
        labels=load_labels(LABELS),
        config_path=cfg,
    )
    run = TimedRun(result, out or root / "run", cfg, time.perf_counter() - t)
    if out is None and not fresh:
        _CACHED = run
    return run
