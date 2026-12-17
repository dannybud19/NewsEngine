"""Nothing in src/ reads the wall clock or real-time timers outside clock.py [O-06, O-30, P1-A].

ruff TID251 bans the same names at lint time; this grep also catches aliased calls like
``loop.time()`` and ``call_later`` that ruff cannot see.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.conftest import REPO_ROOT

SRC = REPO_ROOT / "src" / "newsengine"
ALLOWED = {SRC / "clock.py"}
ALLOWED_DIRS = {SRC / "feed"}  # the terminal feed is a client and may use real time

BANNED = [
    r"datetime\.now\(",
    r"\butcnow\(",
    r"\btime\.time\(",
    r"\btime\.monotonic\(",
    r"\bmonotonic\(",
    r"\basyncio\.sleep\(",
    r"\basyncio\.wait_for\(",
    r"\basyncio\.timeout(_at)?\(",
    r"\bloop\.time\(",
    r"\.call_later\(",
    r"\.call_at\(",
    r"\bdate\.today\(",
]
PATTERN = re.compile("|".join(BANNED))


def offenders(root: Path) -> list[str]:
    hits: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path in ALLOWED or any(d in path.parents for d in ALLOWED_DIRS):
            continue
        for no, line in enumerate(path.read_text().splitlines(), 1):
            if PATTERN.search(line):
                hits.append(f"{path}:{no}: {line.strip()}")
    return hits


def test_no_wall_clock_outside_clock_py() -> None:
    assert offenders(SRC) == []


def test_pattern_catches_each_banned_call(tmp_path: Path) -> None:
    samples = [
        "datetime.now(UTC)",
        "datetime.utcnow()",
        "time.time()",
        "time.monotonic()",
        "await asyncio.sleep(1)",
        "await asyncio.wait_for(x, 8)",
        "async with asyncio.timeout(8):",
        "loop.time()",
        "loop.call_later(1, f)",
        "date.today()",
    ]
    (tmp_path / "bad.py").write_text("\n".join(samples) + "\n")
    assert len(offenders(tmp_path)) == len(samples)


def test_clock_py_is_the_allowed_place() -> None:
    text = (SRC / "clock.py").read_text()
    assert "datetime.now(" in text and "asyncio.sleep(" in text
