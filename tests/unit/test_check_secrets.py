"""scripts/check_secrets.py: his own keys stay out of it, unless git holds them."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

from tests.conftest import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "check_secrets.py"


def test_local_env_is_not_scanned_but_everything_else_is() -> None:
    spec = importlib.util.spec_from_file_location("check_secrets", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = (".env", ".env.k3x", ".env.example", "src/.env", "a.env")
    assert [n for n in names if re.search(module.EXCLUDE, n)] == [".env", ".env.k3x"]


def test_an_env_file_in_git_fails(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".env").write_text("A=1\n")
    subprocess.run(["git", "add", "-f", ".env"], cwd=tmp_path, check=True)
    argv = [sys.executable, str(SCRIPT)]
    done = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 1 and "git holds .env" in done.stdout
