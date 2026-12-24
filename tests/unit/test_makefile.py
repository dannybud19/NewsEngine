"""Offline Makefile entry points."""

import shutil
import subprocess
from pathlib import Path

from tests.conftest import REPO_ROOT


def test_check_all_includes_slow_tests_and_offline_guards() -> None:
    for target in ("check", "check-all"):
        commands = subprocess.check_output(
            ["make", "-n", target, "TEST_WORKERS=4"], cwd=REPO_ROOT, text=True
        )
        selector = "not integration and not slow" if target == "check" else "not integration"
        assert f'-m "{selector}"' in commands
        assert "-n 4 --dist loadfile" in commands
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


def test_install_twice_reuses_venv(tmp_path: Path) -> None:
    uv = tmp_path / "uv"
    uv.write_text("""#!/bin/sh
set -eu
case "$1" in
    venv)
        mkdir "$2" "$2/bin"
        ln -s /bin/true "$2/bin/python"
        ;;
    pip)
        test "$2" = install && test "$3" = --python && test -x "$4"
        echo "$4 $6"
        ;;
    *) exit 1 ;;
esac
""")
    uv.chmod(0o755)
    venv = tmp_path / ".venv"
    for _ in range(2):
        output = subprocess.check_output(
            ["make", "install", f"UV={uv}", f"VENV={venv}"], cwd=REPO_ROOT, text=True
        )
        assert str(venv / "bin/python") in output
        assert ".[dev,yahoo]" in output  # the pre-market price source
