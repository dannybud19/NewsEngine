"""``newsengine notch``: build ``mac/notch`` into a small Mac app and keep it running.

NEVER RUN ON A MAC. The Swift is type-checked on Linux against stand-ins for Apple's frameworks;
the steps below are tested with a stand-in for ``swiftc``, ``codesign`` and ``launchctl``.

It needs Apple's command line tools and nothing else. The new app is built in a folder of its
own first, so a failed build leaves the one that runs alone.
"""

from __future__ import annotations

import argparse
import asyncio
import plistlib
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from newsengine.config import Settings
from newsengine.golive import checks
from newsengine.golive.service import RETRY_S, Mac, _until, bootstrap, not_a_mac, write_plist

LABEL = "com.newsengine.notch"
NAME = "NewsEngineNotch"
SOURCES = ("Notch.swift", "Geometry.swift")
SHOWN = 5  # compiler errors on screen; the first one usually causes the rest

Run = Callable[[list[str]], tuple[int, str]]


def _run(command: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"error: {command[0]}: {type(exc).__name__}"
    return r.returncode, (r.stdout + r.stderr).strip()


def app_path(mac: Mac) -> Path:
    return mac.home / "Applications" / f"{NAME}.app"


def info_plist(port: int) -> bytes:
    return plistlib.dumps(
        {
            "CFBundleIdentifier": LABEL,
            "CFBundleName": NAME,
            "CFBundleExecutable": NAME,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "1.0",
            "CFBundleVersion": "1",
            "LSMinimumSystemVersion": "12.0",  # the first one that measures the notch
            "LSUIElement": True,  # no Dock icon, no menu bar of its own
            "NewsEnginePort": port,
            # Plain http, for this Mac only. macOS blocks it in an app otherwise.
            "NSAppTransportSecurity": {
                "NSAllowsLocalNetworking": True,
                "NSExceptionDomains": {"127.0.0.1": {"NSExceptionAllowsInsecureHTTPLoads": True}},
            },
        }
    )


def job_plist(mac: Mac) -> bytes:
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [str(app_path(mac) / "Contents" / "MacOS" / NAME)],
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},  # after a crash, not after Quit
            "ThrottleInterval": RETRY_S,
            "ProcessType": "Interactive",
            "StandardOutPath": str(mac.log.with_name("notch.log")),
            "StandardErrorPath": str(mac.log.with_name("notch.log")),
        }
    )


def build(source: Path, app: Path, port: int, run: Run, log: Path) -> bool:
    """Make ``app``. On failure print the first errors and one line on what to do."""
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources").mkdir()
    (contents / "Info.plist").write_bytes(info_plist(port))
    shutil.copy(source / "bridge.js", contents / "Resources")
    compiler = ["swiftc", "-O", "-swift-version", "5", "-parse-as-library"]
    files = [str(source / name) for name in SOURCES]
    for command in (
        [*compiler, *files, "-o", str(contents / "MacOS" / NAME)],
        ["codesign", "--force", "--sign", "-", str(app)],  # "-": for this Mac, no account
    ):
        code, out = run(command)
        if code == 0:
            continue
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(out + "\n", encoding="utf-8")
        lines = [x.replace(f"{source}/", "") for x in out.splitlines()]
        errors = [x for x in lines if "error:" in x and not x.lstrip().startswith(("|", "`"))]
        print(f"{command[0]} failed. Nothing on this Mac was changed. The first errors:\n")
        print("\n".join(f"  {x[:300]}" for x in (errors or lines)[:SHOWN]))
        print(f"\nCopy these lines and send them to Claude. All of them are in {log}")
        return False
    return True


async def install(settings: Settings, mac: Mac, root: Path, run: Run = _run) -> int:
    """Build, replace and (re)start it. Safe to repeat."""
    if not_a_mac(mac):
        return 1
    if run(["xcode-select", "-p"])[0]:
        print("Apple's command line tools are missing. Run `xcode-select --install`, wait until")
        print("it is done, then run `make notch` again.")
        return 1
    print("Building the notch window. This can take a minute.")
    app = app_path(mac)
    with tempfile.TemporaryDirectory() as folder:
        new = Path(folder) / app.name
        source = root / "mac" / "notch"
        log = mac.log.with_name("notch-build.log")
        if not build(source, new, settings.api.port, run, log):
            return 1
        mac.launchctl(["bootout", mac.target])  # fails when it was not loaded, which is fine
        if not await _until(mac, 10, lambda: mac.loaded() is None):
            print("The old copy did not stop. Wait a minute, then run `make notch` again.")
            return 1
        run(["pkill", "-x", NAME])  # one he opened by hand: macOS did not start that one
        shutil.rmtree(app, ignore_errors=True)
        app.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(new, app)
    write_plist(mac, job_plist(mac))
    notes = mac.log.with_name("notch.log")
    notes.unlink(missing_ok=True)  # macOS only ever adds to it
    if not await bootstrap(mac):
        print(f"macOS did not accept it as a login item. Start it by hand: open '{app}'")
        return 1

    def said() -> str:
        return notes.read_text(errors="replace")[-1500:] if notes.exists() else ""

    await mac.clock.sleep(2)
    engine = checks.answers(settings.api.host, settings.api.port)
    trouble = ""
    if "pid = " not in (mac.loaded() or ""):
        trouble = "It was built but stopped at once."
    elif engine and not await _until(mac, 15, lambda: "page loaded" in said()):
        trouble = "It runs, but does not show the page although the engine answers."
    if trouble:
        print(f"{trouble} What it said:\n\n{said() or '  nothing'}")
        print("\nCopy these lines and send them to Claude.")
        return 1
    print("The notch window is running, and starts again at every login.")
    print("Right-click it to hide it for an hour or to quit. Remove it with `make notch-off`.")
    if not engine:
        print("\nThe engine is not running, so you see nothing yet. Start it with `make service`.")
    return 0


async def uninstall(mac: Mac, run: Run = _run) -> int:
    if not_a_mac(mac):
        return 1
    was = mac.plist.exists() or app_path(mac).exists() or mac.loaded() is not None
    mac.launchctl(["bootout", mac.target])
    mac.plist.unlink(missing_ok=True)
    stopped = await _until(mac, 10, lambda: mac.loaded() is None)
    run(["pkill", "-x", NAME])  # also one he opened by hand
    shutil.rmtree(app_path(mac), ignore_errors=True)
    if not stopped:
        print("macOS did not stop it. Log out and in again: it will not come back.")
        return 1
    print("The notch window is gone. The engine still runs." if was else "It was not installed.")
    return 0


def main(args: argparse.Namespace) -> int:
    from newsengine.cli import read_settings

    mac = Mac(label=LABEL)
    if args.notch_cmd == "uninstall":
        return asyncio.run(uninstall(mac))
    if not_a_mac(mac):
        return 1
    return asyncio.run(install(read_settings(None), mac, Path.cwd()))
