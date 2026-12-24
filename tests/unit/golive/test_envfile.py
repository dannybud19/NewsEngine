"""``.env`` is changed whole or not at all, and stays private (O-90)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from dotenv import dotenv_values

from newsengine.golive.envfile import EnvFileError, read_env, write_env

OLD = """# my notes
FINNHUB_API_KEY=old-one

# keep me
export OTHER="m m"
NE_API__PORT=8790
FINNHUB_API_KEY=old-two"""


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_changes_one_line_and_keeps_the_rest(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(OLD)
    env.chmod(0o644)
    write_env(
        env, {"FINNHUB_API_KEY": "new"} | {"ANTHROPIC_API_KEY": "added"}
    )  # pragma: allowlist secret
    assert env.read_text() == (
        "# my notes\nFINNHUB_API_KEY=new\n\n# keep me\n"
        'export OTHER="m m"\nNE_API__PORT=8790\nANTHROPIC_API_KEY=added\n'
    )
    assert mode(env) == 0o600
    assert os.listdir(tmp_path) == [".env"]


@pytest.mark.parametrize(
    "value",
    ["plain", "NewsEngine A. B a@b.co", "a#b", "it's", 'say "hi"', "back\\slash", "cash$1", "é"],
)
def test_any_value_reads_back_the_same(tmp_path: Path, value: str) -> None:
    env = tmp_path / ".env"
    write_env(env, {"X": value, "Y": "after"})
    assert read_env(env) == {"X": value, "Y": "after"}


def test_a_value_that_would_change_is_refused_and_nothing_is_touched(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    with pytest.raises(EnvFileError) as err:
        write_env(env, {"MONGODB_URI": "mongodb://u:p${HOME}@h/"})
    assert "HOME" not in str(err.value)
    assert env.read_text() == "A=1\n" and os.listdir(tmp_path) == [".env"]


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_crash_while_saving_leaves_the_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\n")

    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(f"newsengine.golive.envfile.os.{step}", full)
    with pytest.raises(OSError):
        write_env(env, {"A": "2"})
    assert env.read_text() == "A=1\n" and os.listdir(tmp_path) == [".env"]


def test_new_file_starts_from_the_template_and_a_link_stays(tmp_path: Path) -> None:
    real = tmp_path / "real.env"
    env = tmp_path / ".env"
    env.symlink_to(real)
    write_env(env, {"B": "2"}, template="# hello\nA=\nB=\n")
    assert env.is_symlink() and real.read_text() == "# hello\nA=\nB=2\n" and mode(real) == 0o600
    assert dotenv_values(env) == {"A": "", "B": "2"}
