"""Bad settings, the folder lock and the log of ``serve`` [D-02, O-05]."""

from __future__ import annotations

import errno
import json
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest

from newsengine import cli, lock
from newsengine.api import server
from newsengine.config import Settings, load_settings
from newsengine.logging import configure_logging, get_logger, mask_text, route_stdlib_logging


@pytest.mark.parametrize("cmd", [["serve"], ["check-config"], ["feed"], ["db", "init"]])
def test_named_config_must_exist(clean_env: Path, cmd: list[str]) -> None:
    with pytest.raises(SystemExit, match=r"config file not found: nope\.toml"):
        cli.main([*cmd, "--config", "nope.toml"])


@pytest.mark.parametrize(
    ("toml", "words"),
    [
        ("[price]\ntrigger_pct = 'four'", "price.trigger_pct: Input should be a valid number"),
        ("[price]\ntriger_pct = 4", "price.triger_pct: Extra inputs"),
        ("[quiet_hours]\nstart = '9am'", "quiet_hours.start: use a 24-hour time"),
        ("[quiet_hours]\ntz = 'Europe/Lundon'", "unknown time zone 'Europe/Lundon'"),
        ("x = = 1", "is not valid TOML"),
    ],
)
def test_bad_config_is_named_in_one_line(clean_env: Path, toml: str, words: str) -> None:
    Path("config.toml").write_text(toml)
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve"])
    assert words in str(exc.value)


@pytest.mark.parametrize(
    "bad", ["abcd\nefgh-9876", "abcd efgh-9876", "abcd\u200befgh-9876", "abcdéfgh-9876"]
)
def test_malformed_key_is_refused_without_printing_it(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", bad)
    with pytest.raises(SystemExit) as exc:
        cli.main(["check-config"])
    assert "FINNHUB_API_KEY" in str(exc.value) and "9876" not in str(exc.value)
    with pytest.raises(ValueError) as raw:  # nor in a traceback
        load_settings(_env_file=None)
    assert "9876" not in str(raw.value)


def test_pasted_spaces_around_a_key_go(clean_env: Path) -> None:
    Path(".env").write_text(
        'FINNHUB_API_KEY=" abc123\t"\nMASSIVE_API_KEY="  "\nSEC_USER_AGENT=" Ann Example a@b.co "\n'
    )
    s = load_settings()
    assert s.finnhub_api_key and s.finnhub_api_key.get_secret_value() == "abc123"
    assert s.massive_api_key is None
    assert s.sec_user_agent and s.sec_user_agent.get_secret_value() == "Ann Example a@b.co"


# ---------------------------------------------------------------- masking
def test_error_text_and_tracebacks_are_masked(
    clean_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_key = "k3y/with+odd"  # pragma: allowlist secret
    fake_uri = "mongodb://u:p%40ssw0rd@h/"  # pragma: allowlist secret
    s = Settings(_env_file=None, finnhub_api_key=fake_key, mongodb_uri=fake_uri)  # type: ignore[call-arg]
    configure_logging("INFO", json=True, known_secrets=cli.known_secrets(s))
    route_stdlib_logging("INFO", json=True)
    text = mask_text(
        "401 for https://x/q?token=k3y%2Fwith%2Bodd&s=NVDA; k3y/with+odd; p@ssw0rd; ?api_key=other"
    )
    assert text == "401 for https://x/q?token=***&s=NVDA; ***; ***; ?api_key=***"
    for logger in (get_logger("t"), logging.getLogger("uvicorn.error")):
        try:
            raise RuntimeError("bad key k3y/with+odd")
        except RuntimeError:
            logger.error("failed", exc_info=True)
        rec = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert rec["event"] == "failed" and rec["level"] == "error"
        assert "RuntimeError" in rec["exception"] and "k3y" not in rec["exception"]
    logging.getLogger("httpx").info("GET https://x/?token=abc")  # never shown
    assert capsys.readouterr().err == ""


# ---------------------------------------------------------------- which log format
@pytest.mark.parametrize(
    ("terminal", "setting", "as_json"),
    [(True, None, False), (False, None, True), (True, "true", True), (False, "false", False)],
)
def test_text_on_a_terminal_json_elsewhere(
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    terminal: bool,
    setting: str | None,
    as_json: bool,
) -> None:
    if setting:
        monkeypatch.setenv("NE_APP__LOG_JSON", setting)

    def stop(host: str, port: int) -> Any:
        get_logger("t").info("here")
        raise lock.StartError("stop here")

    monkeypatch.setattr(server, "bind_sockets", stop)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: terminal, raising=False)
    with pytest.raises(SystemExit, match="stop here"):
        cli.main(["serve", "--state-dir", str(clean_env / "s")])
    assert capsys.readouterr().err.lstrip().startswith("{") is as_json


# ---------------------------------------------------------------- lock and port
def test_folder_lock(tmp_path: Path) -> None:
    folder = tmp_path / "new" / "state"
    fd = lock.claim_state_dir(folder)
    with pytest.raises(lock.StartError, match=rf"already running \(process {os.getpid()}\)"):
        lock.claim_state_dir(folder)
    os.close(fd)
    os.close(lock.claim_state_dir(folder))
    (tmp_path / "file").write_text("")
    with pytest.raises(lock.StartError, match="cannot write to the state folder"):
        lock.claim_state_dir(tmp_path / "file")


def test_disk_without_locks_still_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(fd: int, op: int) -> None:
        raise OSError(errno.ENOTSUP, "not supported")

    monkeypatch.setattr(lock.fcntl, "flock", unsupported)
    os.close(lock.claim_state_dir(tmp_path))


class _FakeSocket:
    """Binds nothing; ``fail`` maps an address family to the error its bind raises."""

    fail: ClassVar[dict[int, int]] = {}
    closed: ClassVar[list[int]] = []

    def __init__(self, family: int, kind: int, proto: int) -> None:
        self.family = family

    def setsockopt(self, *a: int) -> None: ...

    def bind(self, addr: Any) -> None:
        if self.family in self.fail:
            code = self.fail[self.family]
            raise OSError(code, os.strerror(code))

    def close(self) -> None:
        self.closed.append(self.family)


@pytest.mark.parametrize(
    ("code", "words"),
    [
        (errno.EADDRNOTAVAIL, None),  # no IPv6 here: IPv4 alone will do
        (errno.EADDRINUSE, "port 8787 on localhost is already in use"),
        (errno.EACCES, "port 8787 on localhost cannot be used: Permission denied"),
    ],
)
def test_localhost_takes_both_addresses(
    monkeypatch: pytest.MonkeyPatch, code: int, words: str | None
) -> None:
    four, six = socket.AF_INET, socket.AF_INET6
    infos = [(f, socket.SOCK_STREAM, 6, "", ("x", 8787)) for f in (four, six)]
    monkeypatch.setattr(server.socket, "getaddrinfo", lambda *a, **k: infos)
    monkeypatch.setattr(server.socket, "socket", _FakeSocket)
    monkeypatch.setattr(_FakeSocket, "closed", [])
    assert len(server.bind_sockets("localhost", 8787)) == 2
    monkeypatch.setattr(_FakeSocket, "fail", {six: code})
    if words is None:
        assert len(server.bind_sockets("localhost", 8787)) == 1
        return
    with pytest.raises(lock.StartError, match=words):
        server.bind_sockets("localhost", 8787)
    assert set(_FakeSocket.closed) == {four, six}  # nothing is left bound


@pytest.mark.parametrize("port", ["0", "70000", "-1"])
def test_bad_port(clean_env: Path, port: str) -> None:
    with pytest.raises(SystemExit, match="use a number from 1 to 65535"):
        cli.main(["serve", "--port", port, "--state-dir", str(clean_env / "s")])


def test_ctrl_c_anywhere_is_quiet(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(config: Path | None) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "check_config", interrupted)
    assert cli.main(["check-config"]) == 130
    assert capsys.readouterr().err == "stopped\n"


def test_demo_from_the_wrong_folder(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "bind_sockets", lambda host, port: [])
    with pytest.raises(SystemExit, match="demo recordings not found"):
        cli.main(["serve", "--demo", "--state-dir", "s"])
