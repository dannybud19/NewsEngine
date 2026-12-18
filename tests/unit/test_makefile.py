"""Offline Makefile entry points."""

import shutil
import subprocess
from pathlib import Path

from tests.conftest import REPO_ROOT


def test_check_all_includes_slow_tests_and_offline_guards() -> None:
    for target in ("check", "check-all"):
        commands = subprocess.check_output(["make", "-n", target], cwd=REPO_ROOT, text=True)
        selector = "not integration and not slow" if target == "check" else "not integration"
        assert f'-m "{selector}"' in commands
        assert "not integration" in commands and "--disable-socket" in commands
        assert "--cov-fail-under=85" in commands and "--allow-hosts=127.0.0.1" in commands


def test_docker_lint_optional_offline(tmp_path: Path) -> None:
    make = shutil.which("make")
    assert make
    args = [make, "docker-lint", f"VENV={tmp_path}", "UV=/bin/false"]
    result = subprocess.run(
        args, cwd=REPO_ROOT, env={"PATH": str(tmp_path)}, capture_output=True, text=True
    )
    assert (
        result.returncode == 0 and "hadolint" in result.stdout and "skip" in result.stdout.lower()
    )
    # An installed linter finding errors must still fail the target.
    (tmp_path / "hadolint").symlink_to("/bin/false")
    assert subprocess.run(args, cwd=REPO_ROOT, env={"PATH": str(tmp_path)}).returncode != 0
