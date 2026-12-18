"""Offline Makefile entry points."""

import subprocess

from tests.conftest import REPO_ROOT


def test_check_all_includes_slow_tests_and_offline_guards() -> None:
    for target in ("check", "check-all"):
        commands = subprocess.check_output(["make", "-n", target], cwd=REPO_ROOT, text=True)
        selector = "not integration and not slow" if target == "check" else "not integration"
        assert f'-m "{selector}"' in commands
        assert "not integration" in commands and "--disable-socket" in commands
        assert "--cov-fail-under=85" in commands and "--allow-hosts=127.0.0.1" in commands
