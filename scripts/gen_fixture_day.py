"""Record the P8a fixture day (tests/fakes/fixture_day.py) as replayable JSONL (D-14).

Runs the real engine, adapters and recorder live against the scripted FakeMarket on a
FakeClock, then writes one gzipped JSONL file per provider to
tests/fixtures/recorded/fixture-day/. The end-to-end test and ``newsengine serve --demo``
replay those files through ``ReplayTransport``. Re-run after changing the scenario or the
engine's polling (keys are placeholders and are scrubbed by the recorder anyway, O-45):

    .venv/bin/python scripts/gen_fixture_day.py
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from tests.fakes import fixture_day  # noqa: E402

from newsengine.clock import FakeClock  # noqa: E402

RUN_QUIET_ROUNDS = 32


async def record(out_dir: Path) -> dict[str, int]:
    with tempfile.TemporaryDirectory() as tmp:
        clock = FakeClock(fixture_day.START)
        market = fixture_day.market(clock)
        cfg = fixture_day.settings(app={"record": True, "recordings_dir": tmp})
        eng = fixture_day.build_engine(clock, market.transport, cfg=cfg, record=True)
        await eng.start()
        await clock.run_until(fixture_day.END, quiet_rounds=RUN_QUIET_ROUNDS)
        await eng.stop()
        lines: dict[str, list[str]] = {}
        for path in sorted(Path(tmp).rglob("*.jsonl")):
            for raw in path.read_text(encoding="utf-8").splitlines():
                if raw.strip():
                    lines.setdefault(json.loads(raw)["provider"], []).append(raw)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.jsonl.gz"):
        old.unlink()
    counts = {}
    for provider, rows in sorted(lines.items()):
        rows.sort(key=lambda r: json.loads(r)["ts"])
        data = ("\n".join(rows) + "\n").encode("utf-8")
        # mtime=0: the same recording always gives the same bytes
        (out_dir / f"{provider}.jsonl.gz").write_bytes(gzip.compress(data, mtime=0))
        counts[provider] = len(rows)
    return counts


def main() -> int:
    counts = asyncio.run(record(fixture_day.FIXTURE_DIR))
    print(json.dumps(counts, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
