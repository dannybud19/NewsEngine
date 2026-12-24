"""``service`` against a stand-in for launchctl. Nothing here ran on a Mac (O-90)."""

from __future__ import annotations

import plistlib
import stat
from pathlib import Path

import pytest

from newsengine import cli
from newsengine.golive import checks, service
from newsengine.golive.service import Mac
from tests.unit.golive.world import KEYS, At, settings


class Launchd:
    """Remembers the calls; the job runs from bootstrap to bootout."""

    def __init__(self, *, loaded: bool = False, refuse_first: int = 0, works: bool = True) -> None:
        self.loaded = loaded
        self.refuse = refuse_first
        self.works = works
        self.calls: list[str] = []

    def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(" ".join(args))
        if args[0] == "print":
            return (0, "\tstate = running\n\tpid = 4242\n") if self.loaded else (113, "not found")
        if args[0] == "bootout":
            was, self.loaded = self.loaded, False
            return (0, "") if was else (3, "No such process")
        assert args[0] == "bootstrap"
        if self.refuse:
            self.refuse -= 1
            return 5, "Bootstrap failed: 5: Input/output error"
        self.loaded = True
        return 0, ""


def mac(home: Path, launchd: Launchd, monkeypatch: pytest.MonkeyPatch, other: str = "") -> Mac:
    """``other``: what holds the port when the service does not."""

    def port_state(host: str, port: int) -> str:
        return "ours" if launchd.loaded and launchd.works else other or "free"

    monkeypatch.setattr(checks, "port_state", port_state)
    monkeypatch.setattr(checks, "answers", lambda h, p: port_state(h, p) == "ours")
    return Mac("darwin", home, 501, launchd, At())


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home"


@pytest.fixture
def repo(home: Path) -> Path:
    folder = home / "NewsEngine"
    folder.mkdir(parents=True)
    return folder


async def test_install(
    home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launchd = Launchd(refuse_first=1)
    m = mac(home, launchd, monkeypatch)
    assert await service.install(settings(), m, repo, "/x/.venv/bin/python") == 0
    raw = m.plist.read_bytes()
    assert not any(k.encode() in raw for k in KEYS.values()) and b"zzsecret" not in raw.lower()
    job = plistlib.loads(raw)
    assert job["ProgramArguments"][:5] == [
        "/x/.venv/bin/python",
        "-m",
        "newsengine",
        "service",
        "run",
    ]
    assert job["WorkingDirectory"] == str(repo) and "EnvironmentVariables" not in job
    assert job["KeepAlive"] == {"SuccessfulExit": False} and job["ThrottleInterval"] == 30
    assert launchd.calls[-1] == f"bootstrap gui/501 {m.plist}"
    args = cli._parser().parse_args(job["ProgramArguments"][3:])  # the command really exists
    assert args.log_file == m.log
    assert "http://127.0.0.1:8787/ui/" in capsys.readouterr().out


async def test_install_again_restarts(
    home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launchd = Launchd(loaded=True)
    assert await service.install(settings(), mac(home, launchd, monkeypatch), repo) == 0
    verbs = [c.split()[0] for c in launchd.calls if not c.startswith("print")]
    assert verbs == ["bootout", "bootstrap"]


async def test_install_refuses(
    home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launchd = Launchd()
    m = mac(home, launchd, monkeypatch, other="ours")
    assert await service.install(settings(), m, repo) == 1  # `make run` in another window
    assert "Ctrl-C" in capsys.readouterr().out
    m = mac(home, launchd, monkeypatch)
    assert await service.install(settings(), m, home / "Documents" / "NewsEngine") == 1
    assert "Documents" in capsys.readouterr().out
    m.system = "linux"
    assert await service.install(settings(), m, repo) == 1
    assert "on a Mac only" in capsys.readouterr().out
    assert not m.plist.exists() and all(c.startswith("print") for c in launchd.calls)


async def test_install_says_when_it_does_not_come_up(
    home: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    m = mac(home, Launchd(refuse_first=9), monkeypatch)
    assert await service.install(settings(), m, repo) == 1
    assert "did not accept" in capsys.readouterr().out
    m = mac(home, Launchd(works=False), monkeypatch)
    m.log.write_text("2026-12-17 09:00:00 [error    ] service.stopped  reason=because\n")
    assert await service.install(settings(), m, repo) == 1
    out = capsys.readouterr().out
    assert "does not answer yet" in out and "reason=because" in out


def test_status_and_logs(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launchd = Launchd()
    m = mac(home, launchd, monkeypatch)
    assert service.status(settings(), m) == 1
    assert "Not installed" in capsys.readouterr().out
    assert service.logs(m, 5) == 1
    m.log.parent.mkdir(parents=True)
    lines = [f"2026-12-17 09:00:0{i} [warning  ] w{i}" for i in range(5)]
    lines.insert(3, "2026-12-17 09:00:02 [warning  ] cluster.embedder_fallback wanted=minilm")
    m.log.write_text("\n".join([*lines, "2026-12-17 09:01:00 [info     ] fine"]) + "\n")
    launchd.loaded = True
    assert service.status(settings(), m) == 0
    out = capsys.readouterr().out
    assert "process 4242" in out and "w4" in out and "] w1" not in out and "fine" not in out
    assert "minilm" not in out  # expected on every start
    assert service.logs(m, 2) == 0
    assert capsys.readouterr().out.splitlines() == [
        lines[-1],
        "2026-12-17 09:01:00 [info     ] fine",
    ]


async def test_uninstall_keeps_his_data(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launchd = Launchd(loaded=True)
    m = mac(home, launchd, monkeypatch)
    m.plist.parent.mkdir(parents=True)
    m.plist.touch()
    assert await service.uninstall(m) == 0
    assert not m.plist.exists() and "no longer starts" in capsys.readouterr().out
    assert await service.uninstall(m) == 0
    assert "was not installed" in capsys.readouterr().out


async def test_uninstall_waits_for_a_slow_stop(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launchd = Launchd(loaded=True)
    m = mac(home, launchd, monkeypatch)
    left = [4]

    def slow(args: list[str]) -> tuple[int, str]:
        if args[0] == "bootout":
            return 0, ""  # still stopping
        left[0] -= 1
        launchd.loaded = left[0] > 0
        return launchd(args)

    m.launchctl = slow
    assert await service.uninstall(m) == 0
    left[0] = 999
    assert await service.uninstall(m) == 1
    assert "did not stop it" in capsys.readouterr().out


@pytest.mark.parametrize("cmd", ["install", "uninstall", "status", "logs"])
def test_other_systems_get_one_polite_line(
    cmd: str, clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Mac("linux", clean_env, 501, Launchd(), At())  # never this computer's launchctl
    monkeypatch.setattr(service, "Mac", lambda: fake)
    assert cli.main(["service", cmd]) == 1
    assert "on a Mac only" in capsys.readouterr().out


# ---------------------------------------------------------------- what macOS starts
@pytest.mark.parametrize(
    ("ends", "code", "words"),
    [
        (0, 0, ""),
        (1, 1, ""),
        (SystemExit("bad setting in config.toml"), 0, "bad setting in config.toml"),
        (cli.NotNow("port 8787 is already in use"), 75, "already in use"),
        (RuntimeError("boom zzsecret-key"), 1, "RuntimeError"),
    ],
)
def test_run_exit_codes(
    ends: object,
    code: int,
    words: str,
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a non-zero code makes macOS start it again."""
    from newsengine.logging import RotatingFile, configure_logging

    async def serve(args: object) -> object:
        # as the real one does once it has read the keys
        sink = RotatingFile(log)
        configure_logging("INFO", json=False, known_secrets=["zzsecret-key"], sink=sink)
        if isinstance(ends, BaseException):
            raise ends
        return ends

    log = clean_env / "logs" / "engine.log"
    monkeypatch.setattr(cli, "serve", serve)
    assert cli.main(["service", "run", "--log-file", str(log)]) == code
    text = log.read_text() if log.exists() else ""
    assert words in text and "zzsecret" not in text
    if text:
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
