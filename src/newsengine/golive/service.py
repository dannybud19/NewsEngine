"""``newsengine service``: the engine as a macOS LaunchAgent [O-90].

NOT YET TRIED ON A MAC. The property list and the ``launchctl`` calls are tested against a
stand-in only.

The property list holds paths and nothing else: keys are read from ``.env`` in the working
directory. macOS restarts the program only when it ends with an error (``KeepAlive`` with
``SuccessfulExit`` false), so :func:`run` ends without one when starting again cannot help, a
bad setting for instance, and writes the reason in the log.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import plistlib
import re
import subprocess
import sys
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from newsengine.clock import Clock, SystemClock
from newsengine.config import Settings
from newsengine.golive import checks, doctor
from newsengine.logging import RotatingFile, configure_logging, get_logger, route_stdlib_logging

log = get_logger(__name__)

LABEL = "com.newsengine.engine"
STOP_S = 20  # how long macOS waits before it kills the program
START_S = 60  # imports, the market calendar and the first answer
RETRY_S = 30
RAW_LOG_MAX = 1_000_000
EXPECTED = "cluster.embedder_"  # no MiniLM, on every start: that is the plan [O-91]


def _launchctl(args: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, type(exc).__name__
    return r.returncode, (r.stdout + r.stderr).strip()


@dataclass
class Mac:
    """This computer. Tests replace all of it."""

    system: str = sys.platform
    home: Path = field(default_factory=Path.home)
    uid: int = field(default_factory=os.getuid)
    launchctl: Callable[[list[str]], tuple[int, str]] = _launchctl
    clock: Clock = field(default_factory=SystemClock)
    label: str = LABEL  # the notch window has its own (golive/notch.py)

    @property
    def plist(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def log(self) -> Path:
        return self.home / "Library" / "Logs" / "NewsEngine" / "engine.log"

    @property
    def raw_log(self) -> Path:
        """What Python says before the engine's own log is open."""
        return self.log.with_name("start.log")

    @property
    def domain(self) -> str:
        return f"gui/{self.uid}"

    @property
    def target(self) -> str:
        return f"{self.domain}/{self.label}"

    def loaded(self) -> str | None:
        """What launchctl knows about the job, or None when it is not loaded."""
        code, out = self.launchctl(["print", self.target])
        return out if code == 0 else None


def not_a_mac(mac: Mac) -> bool:
    if mac.system == "darwin":
        return False
    print("This works on a Mac only. Here, use `make run`, or Docker (see README.md).")
    return True


def plist_bytes(mac: Mac, root: Path, python: str) -> bytes:
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [
                *(python, "-m", "newsengine", "service", "run"),
                *("--log-file", str(mac.log)),
            ],
            "WorkingDirectory": str(root),
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": RETRY_S,
            "ExitTimeOut": STOP_S,
            "ProcessType": "Interactive",  # meant to avoid the slow lane for background work
            "Umask": 0o077,
            "StandardOutPath": str(mac.raw_log),
            "StandardErrorPath": str(mac.raw_log),
        }
    )


# ---------------------------------------------------------------- install / uninstall
async def _until(mac: Mac, seconds: int, done: Callable[[], bool]) -> bool:
    for _ in range(seconds):
        if done():
            return True
        await mac.clock.sleep(1)
    return done()


def write_plist(mac: Mac, content: bytes) -> None:
    mac.log.parent.mkdir(parents=True, exist_ok=True)
    mac.plist.parent.mkdir(parents=True, exist_ok=True)
    new = mac.plist.with_suffix(".tmp")
    new.write_bytes(content)
    os.replace(new, mac.plist)


async def bootstrap(mac: Mac) -> bool:
    for attempt in range(3):  # right after a stop macOS can refuse the first try
        if attempt:
            await mac.clock.sleep(2)
        code, _ = mac.launchctl(["bootstrap", mac.domain, str(mac.plist)])
        if code == 0:
            return True
    return False


async def install(settings: Settings, mac: Mac, root: Path, python: str = sys.executable) -> int:
    """Write the property list and (re)start the job. Safe to repeat."""
    if not_a_mac(mac):
        return 1
    host, port = settings.api.host, settings.api.port
    inside = checks.guarded_folder(root, mac.home)
    if inside:
        print(
            f"NewsEngine is inside {inside}, which macOS closes to background programs. Move "
            "the folder to your home folder, run `make install` there, then try again."
        )
        return 1
    if mac.loaded() is None and checks.port_state(host, port) != "free":
        print(
            f"Something already uses port {port}, perhaps `make run` or `make demo` in another "
            "window. Stop it there with Ctrl-C, then run `make service` again."
        )
        return 1
    write_plist(mac, plist_bytes(mac, root, python))
    mac.launchctl(["bootout", mac.target])  # fails when it was not loaded, which is fine
    stopped = lambda: mac.loaded() is None and checks.port_state(host, port) == "free"  # noqa: E731
    if not await _until(mac, STOP_S + 10, stopped):
        print("The old copy did not stop. Wait a minute, then run `make service` again.")
        return 1
    if not await bootstrap(mac):
        print("macOS did not accept the service. NewsEngine is not running in the background.")
        print("Use `make run` for now. This part has not been tried on a real Mac yet.")
        return 1
    if not await _until(mac, START_S, lambda: checks.answers(host, port)):
        print("It was started but does not answer yet. The end of its log:\n")
        logs(mac, 15)
        return 1
    print(
        f"NewsEngine is running, and starts again at every login.\n\n  http://127.0.0.1:{port}/ui/"
    )
    print(f"\nLog: {mac.log}\nStop it for good with `make service-off`.")
    return 0


async def uninstall(mac: Mac) -> int:
    if not_a_mac(mac):
        return 1
    was = mac.plist.exists() or mac.loaded() is not None
    mac.launchctl(["bootout", mac.target])
    mac.plist.unlink(missing_ok=True)
    if not await _until(mac, STOP_S + 10, lambda: mac.loaded() is None):
        print("macOS did not stop it. Log out and in again: it will not come back.")
        return 1
    print("Stopped. It no longer starts at login." if was else "It was not installed.")
    print("Your .env, alerts and log are still there.")
    return 0


# ---------------------------------------------------------------- status / logs
def _tail(path: Path, n: int) -> list[str]:
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            return [line.rstrip("\n") for line in deque(f, maxlen=max(n, 0))]
    except OSError:
        return []


def status(settings: Settings, mac: Mac) -> int:
    if not_a_mac(mac):
        return 1
    out = mac.loaded()
    up = checks.answers(settings.api.host, settings.api.port)
    pid = re.search(r"^\s*pid = (\d+)", out or "", re.M)
    if out is None:
        installed = mac.plist.exists()
        print(
            "Installed, but macOS has not started it. Run `make service`."
            if installed
            else "Not installed. Run `make service`."
        )
        if up:
            print("A NewsEngine you started by hand is running.")
        return 1
    if pid and up:
        print(f"Running (process {pid.group(1)}): http://127.0.0.1:{settings.api.port}/ui/")
    elif pid:
        print(f"Started (process {pid.group(1)}), but it does not answer.")
    else:
        print("Not running: it stopped and macOS is not going to start it by itself, or not yet.")
        print("After a fix, run `make service`.")
    lines = [x for x in _tail(mac.log, 2000) if EXPECTED not in x]
    trouble = [x for x in lines if re.search(r"\[(warning|error|critical)", x)][-3:]
    if trouble:
        print("\nLast warnings in the log:")
        for line in trouble:
            print(f"  {line[:300]}")
    return 0 if pid and up else 1


def logs(mac: Mac, lines: int, *, follow: bool = False) -> int:
    if not_a_mac(mac):
        return 1
    found = _tail(mac.log, lines)
    early = [] if found else _tail(mac.raw_log, lines)
    if not found and not early:
        print(f"No log yet at {mac.log}")
        return 1
    if follow:
        os.execvp("tail", ["tail", "-n", str(lines), "-F", str(mac.log)])
    print("\n".join(found or early))
    return 0


# ---------------------------------------------------------------- what macOS starts
def run(log_file: Path) -> int:
    """``serve`` for launchd. 0 = finished, or no point in trying again; else macOS restarts
    it after ``RETRY_S`` seconds."""
    from newsengine import cli

    try:  # launchd appends to this file for ever: start over when it is big
        if os.fstat(2).st_size > RAW_LOG_MAX:
            os.ftruncate(2, 0)
    except OSError:
        pass
    sink = RotatingFile(log_file)
    configure_logging("INFO", json=False, sink=sink)
    route_stdlib_logging("INFO", json=False, sink=sink)
    args = cli._parser().parse_args(["serve", "--log-file", str(log_file)])
    try:
        return asyncio.run(cli.serve(args))
    except cli.NotNow as exc:
        log.warning("service.waiting", reason=str(exc), again_in_s=RETRY_S)
        return 75
    except SystemExit as exc:
        if exc.code in (None, 0):
            return 0
        log.error("service.stopped", reason=str(exc.code), fix="`make doctor`, then `make service`")
        return 0
    except Exception:
        log.error("service.crashed", exc_info=True, again_in_s=RETRY_S)
        return 1


def main(args: argparse.Namespace) -> int:
    from newsengine.cli import read_settings

    mac = Mac()
    if args.service_cmd == "run":
        return run(args.log_file)
    if args.service_cmd == "uninstall":
        return asyncio.run(uninstall(mac))
    if args.service_cmd == "logs":
        return logs(mac, args.lines, follow=args.follow)
    if not_a_mac(mac):
        return 1
    if args.service_cmd == "status":
        return status(read_settings(None), mac)
    if asyncio.run(doctor.main()):
        print("The service was not started. Fix the line marked FAIL first.")
        return 1
    print()
    return asyncio.run(install(read_settings(None), mac, Path.cwd()))
