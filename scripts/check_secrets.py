"""Fail if detect-secrets finds a secret that is not in .secrets.baseline.

Read-only: the baseline is never rewritten (``detect-secrets scan --baseline`` rewrites it and
exits 0, so it is not a gate). Secrets are compared by (file, hash), not line number, so
editing a file with a known test fake does not fail the check.
Update the baseline on purpose with: detect-secrets scan --all-files ... > .secrets.baseline
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

EXCLUDE = (
    r"^(\.venv|\.git|\.mypy_cache|\.ruff_cache|\.pytest_cache|htmlcov|state|data|runs)/"
    r"|^\.secrets\.baseline$"
    r"|^\.env$|^\.env\.(?!example$)"  # his own keys: git ignores these files
)


def found(results: dict[str, list[dict[str, str]]]) -> set[tuple[str, str]]:
    return {(f, s["hashed_secret"]) for f, items in results.items() for s in items}


def main() -> int:
    listed = subprocess.run(["git", "ls-files", ".env", ".env.*"], capture_output=True, text=True)
    if tracked := sorted(set(listed.stdout.split()) - {".env.example"}):
        print(f"git holds {', '.join(tracked)}: take it out, and replace every key in it.")
        return 1
    exe = Path(sys.executable).with_name("detect-secrets")
    out = subprocess.run(
        [str(exe), "scan", "--all-files", "--exclude-files", EXCLUDE],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    baseline = json.loads(Path(".secrets.baseline").read_text())
    new = found(json.loads(out)["results"]) - found(baseline["results"])
    for path, digest in sorted(new):
        print(f"NEW SECRET: {path} (hash {digest[:12]})")
    if new:
        print("Remove it, or add it to the baseline on purpose if it is a test fake.")
        return 1
    print("detect-secrets: no new secrets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
