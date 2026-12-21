"""Golden: the fixture day replayed twice gives byte-identical alerts.jsonl, equal to the
committed golden file (ARCH 17) [D-14, O-06].

After an intended behaviour change, regenerate with
``UPDATE_GOLDEN=1 .venv/bin/pytest tests/replay/test_golden.py`` and review the diff.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.replay.shared import GOLDEN, fixture_run


@pytest.mark.slow
async def test_replay_deterministic_and_matches_golden(tmp_path: Path) -> None:
    first = await fixture_run()
    second = await fixture_run(tmp_path / "again", fresh=True)
    a = (first.out / "alerts.jsonl").read_bytes()
    b = (second.out / "alerts.jsonl").read_bytes()
    assert a == b, "same recordings + same config must give identical alerts"
    assert (first.out / "stories.jsonl").read_bytes() == (second.out / "stories.jsonl").read_bytes()
    assert (first.out / "events.jsonl").read_bytes() == (second.out / "events.jsonl").read_bytes()
    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN.write_bytes(a)
    assert a == GOLDEN.read_bytes(), "alerts changed: review, then UPDATE_GOLDEN=1 (see docstring)"
    # the golden day is the P8a story: 3 interrupts and the deferred MSFT earnings
    rows = first.result.alerts
    pushed = sorted(x.kind.value for x in rows if x.tier.value == "interrupt")
    assert pushed == ["early_move", "market_wide", "price_only"]
