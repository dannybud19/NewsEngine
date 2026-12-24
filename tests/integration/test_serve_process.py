"""``newsengine serve`` as a real process: Ctrl-C, a second copy, a taken port. The demo needs
no key and no network; the only sockets are on 127.0.0.1."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest

from tests.conftest import REPO_ROOT

pytestmark = pytest.mark.integration

Start = Callable[..., "subprocess.Popen[str]"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Start]:
    """Run ``serve --demo`` from the repository with none of the owner's settings."""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}
    procs: list[subprocess.Popen[str]] = []

    def run(port: int, state: str = "a") -> subprocess.Popen[str]:
        argv = [sys.executable, "-m", "newsengine", "serve", "--demo", "--port", str(port)]
        p = subprocess.Popen(
            [*argv, "--config", "config.toml", "--state-dir", str(tmp_path / state)],
            cwd=REPO_ROOT,
            env=env,
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            text=True,
        )
        procs.append(p)
        return p

    yield run
    for p in procs:
        if p.poll() is None:
            p.kill()
        p.wait()
        if p.stderr:
            p.stderr.close()


def wait_up(port: int, p: subprocess.Popen[str]) -> None:
    for _ in range(300):
        assert p.poll() is None, p.communicate()[1]
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=5).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise AssertionError("the server did not come up")


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_ends_the_server_while_three_pages_are_open(start: Start, sig: int) -> None:
    port = free_port()
    p = start(port)
    wait_up(port, p)
    socks = [socket.create_connection(("127.0.0.1", port), timeout=10) for _ in range(3)]
    for s in socks:
        s.sendall(b"GET /stream HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        seen = b""
        while b"event: snapshot" not in seen:
            seen += s.recv(65536)
    began = time.monotonic()
    p.send_signal(sig)
    _, err = p.communicate(timeout=20)
    assert time.monotonic() - began < 5
    for s in socks:
        s.close()
    assert p.returncode == 0
    assert "Traceback" not in err and "engine.stopped" in err
    for line in err.splitlines():  # not a terminal: every line is JSON, uvicorn's too
        json.loads(line)


def test_second_copy_and_taken_port_end_before_the_engine(start: Start, tmp_path: Path) -> None:
    port = free_port()
    first = start(port)
    wait_up(port, first)
    for state, words in (("a", "already running"), ("b", f"port {port}")):
        second = start(port if state == "b" else free_port(), state)
        _, err = second.communicate(timeout=30)
        assert second.returncode == 1
        assert len(err.splitlines()) == 1 and words in err, err
    assert str(first.pid) in (tmp_path / "a" / "engine.lock").read_text()
    assert not (tmp_path / "b" / "local.sqlite3").exists()  # no engine was built
    first.kill()  # a crash leaves no stale lock
    first.communicate()
    port = free_port()
    wait_up(port, start(port))
