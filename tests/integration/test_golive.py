"""Go-live against real sockets on 127.0.0.1: a pretend internet for ``doctor``, a real terminal
for ``setup``, and a stand-in ``launchctl`` that starts the real engine. No Mac was involved."""

from __future__ import annotations

import contextlib
import os
import plistlib
import pty
import select
import signal
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from newsengine.golive import checks, service
from newsengine.golive.checks import Net
from newsengine.golive.envfile import read_env
from newsengine.golive.service import LABEL, Mac
from tests.conftest import REPO_ROOT
from tests.integration.test_serve_process import free_port
from tests.unit.golive.world import HOSTS, good, settings

pytestmark = pytest.mark.integration
ENV = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}


# ---------------------------------------------------------------- doctor
class Internet(httpx.AsyncBaseTransport):
    """Sends every request to one local server, which finds the real host in ``X-For``."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        headers = [*request.headers.raw, (b"X-For", request.url.host.encode())]
        url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        return await self.inner.handle_async_request(
            httpx.Request(request.method, url, headers=headers, extensions=request.extensions)
        )


@pytest.fixture
def internet() -> Iterator[ThreadingHTTPServer]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status = self.server.status  # type: ignore[attr-defined]
            if status == "hang":
                self.server.quit.wait(20)  # type: ignore[attr-defined]
                return
            url = f"https://{self.headers['X-For']}{self.path}"
            r = good(httpx.Request("GET", url))
            body = r.content if status == 200 else b"zzsecret"
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None: ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.quit = threading.Event()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.quit.set()  # type: ignore[attr-defined]
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.mark.parametrize(
    ("status", "alpaca", "rest", "words"),
    [
        (200, "ok", "ok", "work"),
        (401, "FAIL", "warn", "refused this (HTTP 401)"),
        (403, "FAIL", "warn", "refused this (HTTP 403)"),
        (429, "warn", "warn", "too many requests"),
        ("hang", "FAIL", "warn", "no usable answer"),
    ],
)
async def test_every_key_check_over_a_real_connection(
    internet: ThreadingHTTPServer, status: int | str, alpaca: str, rest: str, words: str
) -> None:
    internet.status = status  # type: ignore[attr-defined]
    net = Net(transport=Internet(internet.server_address[1]), timeout_s=0.5)
    for name, check in checks.NET_CHECKS:
        if name not in HOSTS:
            continue
        for c in await checks.guarded(name, net, check(settings(), net)):
            assert c.level == (alpaca if name == "Alpaca" else rest), c
            assert "zzsecret" not in c.text.lower()
            if name not in ("Company feeds", "SEC filings", "Alpaca") or status != 200:
                assert name == "Company feeds" or words in c.text


def test_port_state() -> None:
    port = free_port()
    assert checks.port_state("127.0.0.1", port) == "free"
    server = ThreadingHTTPServer(("127.0.0.1", port), BaseHTTPRequestHandler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        assert checks.port_state("127.0.0.1", port) == "taken"  # a web server, but not ours
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert checks.port_state("127.0.0.1", 0) == "bad"


# ---------------------------------------------------------------- setup in a real terminal
SLOW_SETUP = """
import asyncio, httpx
from newsengine import cli
from newsengine.golive import setup
from newsengine.golive.checks import Net
from tests.unit.golive.world import good

async def slow(request):
    await asyncio.sleep(1.5)
    return good(request)

setup.Net = lambda: Net(transport=httpx.MockTransport(slow))
raise SystemExit(cli.main(["setup"]))
"""


class Screen:
    """A person at a real terminal: sees what is printed, types, presses Ctrl-C."""

    def __init__(self, folder: Path, *argv: str) -> None:
        self.text = ""
        self.read_to = 0
        self.echo_is_back = True
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # pragma: no cover (the child)
            os.chdir(folder)
            env = {**ENV, "PYTHONPATH": str(REPO_ROOT)}
            os.execve(sys.executable, [sys.executable, *argv], env)

    def _more(self, seconds: float) -> bool:
        if not select.select([self.fd], [], [], seconds)[0]:
            return False
        try:
            data = os.read(self.fd, 4096)
        except OSError:  # the other side is gone
            return False
        self.text += data.decode()
        return bool(data)

    def wait_for(self, words: str) -> None:
        while words not in self.text[self.read_to :]:
            assert self._more(30), self.text
        self.read_to = self.text.index(words, self.read_to) + len(words)

    def type(self, text: str) -> None:
        os.write(self.fd, text.encode())

    def end(self, seconds: float = 30) -> int:
        """The exit code, or -9 when it had to be killed."""
        until = time.monotonic() + seconds
        while self._more(max(0.0, until - time.monotonic())):
            pass
        while time.monotonic() < until:
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                break
            time.sleep(0.05)
        else:
            os.kill(self.pid, signal.SIGKILL)
            _, status = os.waitpid(self.pid, 0)
        with contextlib.suppress(termios.error):  # Linux still answers here
            self.echo_is_back = bool(termios.tcgetattr(self.fd)[3] & termios.ECHO)
        os.close(self.fd)
        return os.waitstatus_to_exitcode(status)


def test_setup_never_shows_a_key_even_one_pasted_too_early(tmp_path: Path) -> None:
    (tmp_path / "config.toml").touch()
    who = Screen(tmp_path, "-c", SLOW_SETUP)
    who.wait_for("Key ID (hidden, Enter skips):")
    who.type("zzid\n")
    who.wait_for("Secret key (hidden, Enter skips):")
    who.type("zzsecretkey\n")
    who.wait_for("Testing...")
    who.type("zzsecretkey\nzzagain")  # did it work? paste it once more
    who.wait_for("Your name (Enter skips):")
    who.type("Jo B\n")
    who.wait_for("Your email (Enter skips):")
    who.type("jo@example.org\n")
    who.wait_for("Testing...")
    who.type("zzfinn\n")  # the next key, before it is asked for
    for _ in range(4):
        who.wait_for("skips):")
        who.type("\n")
    who.wait_for("Checking everything.")
    assert who.end() == 0, who.text
    assert "Jo B" in who.text  # a name is shown, a key never
    assert "zz" not in who.text, who.text
    saved = read_env(tmp_path / ".env")
    assert saved["SEC_USER_AGENT"] == "NewsEngine Jo B jo@example.org"
    assert saved["ALPACA_API_SECRET_KEY"] == "zzsecretkey"  # pragma: allowlist secret
    assert "FINNHUB_API_KEY" not in saved
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("at", ["Key ID", "Secret key", "Testing...", "Your name", "Your email"])
def test_one_ctrl_c_stops_setup(tmp_path: Path, at: str) -> None:
    (tmp_path / "config.toml").touch()
    who = Screen(tmp_path, "-c", SLOW_SETUP)
    answers = {"Key ID": "zzid", "Secret key": "zzsecretkey", "Testing...": "", "Your name": "Jo"}
    for place, answer in [*answers.items(), ("Your email", "")]:
        who.wait_for(place)
        if place != "Testing...":
            who.wait_for("): ")
        if place == at:
            break
        if answer:
            who.type(answer + "\n")
    who.type("\x03")
    assert who.end(8) == 130, who.text
    assert who.echo_is_back
    assert who.text.rstrip().endswith("stopped") and "Traceback" not in who.text
    assert (tmp_path / ".env").exists() == at.startswith("Your")  # what was saved stays


# ---------------------------------------------------------------- the service
CONFIG = """
[app]
record = false
[providers.price]
chain = []
[providers.news]
primaries = []
media_chain = []
enrichers = []
"""
LAUNCHCTL = f"""#!{sys.executable}
import os, pathlib, plistlib, signal, subprocess, sys
here = pathlib.Path(__file__).parent
pid = here / "pid"
def alive():
    ps = ["ps", "-o", "stat=", "-p", pid.read_text()]
    state = subprocess.run(ps, capture_output=True, text=True).stdout.strip()
    return state != "" and state[0] != "Z"
cmd = sys.argv[1]
if cmd == "print":
    if not pid.exists():
        sys.exit(113)
    print("\\tpid = " + pid.read_text() if alive() else "\\tstate = not running")
elif cmd == "bootout":
    if not pid.exists():
        sys.exit(3)
    if alive():
        os.kill(int(pid.read_text()), signal.SIGTERM)
    pid.unlink()
elif cmd == "bootstrap":
    job = plistlib.loads(pathlib.Path(sys.argv[3]).read_bytes())
    out = open(job["StandardErrorPath"], "a")
    p = subprocess.Popen(job["ProgramArguments"], cwd=job["WorkingDirectory"], stdout=out,
                         stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
    pid.write_text(str(p.pid))
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    folder = tmp_path / "NewsEngine"
    folder.mkdir()
    (folder / "config.toml").write_text(CONFIG)
    (folder / ".env").write_text(f"NE_API__PORT={free_port()}\nFINNHUB_API_KEY=zzsecret-key\n")
    return folder


async def test_install_status_restart_uninstall(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from newsengine.cli import read_settings

    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "launchctl").write_text(LAUNCHCTL)
    (tools / "launchctl").chmod(0o755)
    for name in list(os.environ):
        if name not in ENV:
            monkeypatch.delenv(name)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.chdir(repo)
    mac = Mac("darwin", tmp_path / "home")
    cfg = read_settings(None)
    try:
        assert await service.install(cfg, mac, repo) == 0
        assert service.status(cfg, mac) == 0
        first = (tools / "pid").read_text()
        assert f"process {first}" in capsys.readouterr().out
        assert await service.install(cfg, mac, repo) == 0  # again: a new process
        assert (tools / "pid").read_text() != first
        assert await service.uninstall(mac) == 0
    finally:
        if (tools / "pid").exists():
            os.kill(int((tools / "pid").read_text()), signal.SIGKILL)
    for _ in range(100):
        if not checks.answers(cfg.api.host, cfg.api.port):
            break
        time.sleep(0.1)
    assert service.status(cfg, mac) == 1
    assert "Not installed" in capsys.readouterr().out
    text = mac.log.read_text()
    assert "api.listening" in text and "Traceback" not in text
    assert "zzsecret" not in text + mac.raw_log.read_text()
    assert not (mac.home / "Library" / "LaunchAgents" / f"{LABEL}.plist").exists()


def run_service(repo: Path, log: Path) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, "-m", "newsengine", "service", "run", "--log-file", str(log)]
    return subprocess.run(argv, cwd=repo, env=ENV, capture_output=True, text=True, timeout=60)


def test_only_a_fault_that_can_pass_is_tried_again(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "engine.log"
    port = int(read_env(repo / ".env")["NE_API__PORT"])
    server = ThreadingHTTPServer(("127.0.0.1", port), BaseHTTPRequestHandler)
    try:
        assert run_service(repo, log).returncode == 75  # taken port: macOS tries again
    finally:
        server.server_close()
    assert "service.waiting" in log.read_text()
    with (repo / ".env").open("a") as f:
        f.write('MASSIVE_API_KEY="zzsecret with space"\n')  # pragma: allowlist secret
    done = run_service(repo, log)
    assert done.returncode == 0  # a bad setting: macOS leaves it stopped
    text = log.read_text()
    assert "service.stopped" in text and "MASSIVE_API_KEY" in text and "make doctor" in text
    assert "zzsecret" not in text + done.stdout + done.stderr
    assert "Traceback" not in done.stderr


def test_plist_reads_as_a_property_list(tmp_path: Path) -> None:
    raw = service.plist_bytes(Mac("darwin", tmp_path, 501), REPO_ROOT, sys.executable)
    assert raw.startswith(b"<?xml") and plistlib.loads(raw)["Label"] == LABEL
