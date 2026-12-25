"""``notch`` with stand-ins for swiftc, codesign, xcode-select and launchctl. Nothing here ran on
a Mac, and nothing here proves that Apple's compiler accepts the Swift."""

from __future__ import annotations

import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

from newsengine import cli
from newsengine.golive import checks, notch, service
from newsengine.golive.service import Mac
from tests.conftest import REPO_ROOT
from tests.unit.golive.world import At, settings

SOURCE = REPO_ROOT / "mac" / "notch"
# as Swift 6.1 prints it, with the drawing below each error
REFUSED = """\
{at}/Notch.swift:290:52: error: value of type 'NotchPanel' has no member 'orderFront2'
288 |         if ready {{
290 |             if !panel.isVisible {{ panel.orderFront2() }}
    |                                          `- error: value of type 'NotchPanel' has no member
{at}/Notch.swift:12:1: warning: this is only a warning
"""


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Five small programs first in PATH. Each writes down how it was called."""
    folder = tmp_path / "tools"
    folder.mkdir()
    job = tmp_path / "job"
    bodies = {
        "xcode-select": "",
        # -o is the last argument but one
        "swiftc": 'while [ $# -gt 1 ]; do shift; done\nprintf app > "$1"\n',
        "codesign": "",
        "pkill": "",
        "launchctl": f"""case "$1" in
print) [ -e {job} ] && echo "	pid = 77" || exit 113 ;;
bootout) rm {job} 2>/dev/null || exit 3 ;;
bootstrap) touch {job} ;;
esac
""",
    }
    for name, body in bodies.items():
        file = folder / name
        file.write_text(f'#!/bin/sh\necho "{name} $*" >> {tmp_path}/calls\n{body}')
        file.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")
    monkeypatch.setattr(checks, "answers", lambda host, port: False)
    return folder


def mac(tmp_path: Path) -> Mac:
    home = tmp_path / "home"
    return Mac("darwin", home, 501, clock=At(), label=notch.LABEL)


def calls(tmp_path: Path) -> list[str]:
    return [
        c.split()[0] + " " + c.split()[1] for c in (tmp_path / "calls").read_text().split("\n") if c
    ]


async def test_install_then_remove(
    tools: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    m = mac(tmp_path)
    cfg = settings()
    cfg.api.port = 8788
    assert await notch.install(cfg, m, REPO_ROOT) == 0
    out = capsys.readouterr().out
    assert "running" in out and "make service" in out  # and says why nothing shows yet

    app = m.home / "Applications" / "NewsEngineNotch.app"
    info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    assert info["NewsEnginePort"] == 8788 and info["LSUIElement"] is True
    assert info["NSAppTransportSecurity"]["NSAllowsLocalNetworking"] is True
    assert "NSAllowsArbitraryLoads" not in info["NSAppTransportSecurity"]
    assert (app / "Contents" / "Resources" / "bridge.js").is_file()

    job = plistlib.loads(m.plist.read_bytes())
    assert m.plist.name == "com.newsengine.notch.plist"  # beside the engine's, not over it
    assert Path(job["ProgramArguments"][0]).read_text() == "app"
    assert job["KeepAlive"] == {"SuccessfulExit": False}, "Quit must stay quit"
    done = calls(tmp_path)
    assert done.index("codesign --force") > done.index("swiftc -O")

    assert await notch.install(cfg, m, REPO_ROOT) == 0  # again: replaced and restarted
    assert calls(tmp_path).count("launchctl bootstrap") == 2
    assert await notch.uninstall(m) == 0
    assert f"pkill -x {notch.NAME}" in (tmp_path / "calls").read_text().splitlines()[-1], (
        "one he opened by hand goes too"
    )
    assert not app.exists() and not m.plist.exists()
    assert "gone" in capsys.readouterr().out
    assert await notch.uninstall(m) == 0
    assert "was not installed" in capsys.readouterr().out


async def test_compiler_errors_are_short_and_the_old_one_stays(
    tools: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    m = mac(tmp_path)
    assert await notch.install(settings(), m, REPO_ROOT) == 0
    capsys.readouterr()
    (tools / "swiftc").write_text(
        f"#!/bin/sh\ncat <<'END' >&2\n{REFUSED.format(at=SOURCE)}END\nexit 1\n"
    )
    assert await notch.install(settings(), m, REPO_ROOT) == 1
    out = capsys.readouterr().out
    assert "  Notch.swift:290:52: error: value of type" in out and out.count("error:") == 1
    assert "send them to Claude" in out and "only a warning" not in out
    log = m.log.with_name("notch-build.log")
    assert str(log) in out and "only a warning" in log.read_text()
    assert notch.app_path(m).exists() and m.loaded(), "the one that worked still runs"


async def test_waits_for_the_page_when_the_engine_runs(
    tools: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    m = mac(tmp_path)
    monkeypatch.setattr(checks, "answers", lambda host, port: True)
    said = m.log.with_name("notch.log")
    launchctl = (tools / "launchctl").read_text()
    for line, code in (("no page: error -1022", 1), ("page loaded", 0)):
        text = launchctl.replace("bootstrap)", f"bootstrap) echo '{line}' > {said};")
        (tools / "launchctl").write_text(text)
        assert await notch.install(settings(), m, REPO_ROOT) == code
        out = capsys.readouterr().out
        assert ("error -1022" in out) == bool(code) and "make service" not in out


async def test_says_what_is_missing(
    tools: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    m = mac(tmp_path)
    (tools / "launchctl").write_text("#!/bin/sh\n[ $1 = print ] && exit 113\nexit 0\n")
    assert await notch.install(settings(), m, REPO_ROOT) == 1
    assert "stopped at once" in capsys.readouterr().out
    (tools / "launchctl").write_text("#!/bin/sh\n[ $1 = bootout ] && exit 3\nexit 113\n")
    assert await notch.install(settings(), m, REPO_ROOT) == 1
    assert "Start it by hand" in capsys.readouterr().out
    (tools / "xcode-select").write_text("#!/bin/sh\nexit 2\n")
    assert await notch.install(settings(), m, REPO_ROOT) == 1
    assert "xcode-select --install" in capsys.readouterr().out


@pytest.mark.parametrize("cmd", ["install", "uninstall"])
def test_other_systems_get_one_polite_line(
    cmd: str, clean_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(notch, "Mac", lambda label: Mac("linux", clean_env, 501, label=label))
    assert cli.main(["notch", cmd]) == 1
    assert "on a Mac only" in capsys.readouterr().out


def test_the_engine_keeps_its_own_name() -> None:
    assert Mac("darwin").target.endswith(service.LABEL) and notch.LABEL != service.LABEL


@pytest.mark.skipif(not shutil.which("swiftc"), reason="no Swift compiler here")
def test_geometry(tmp_path: Path) -> None:
    check = Path(__file__).with_name("geometry_check.swift")
    program = tmp_path / "check"
    subprocess.run(
        [
            "swiftc",
            "-parse-as-library",
            str(SOURCE / "Geometry.swift"),
            str(check),
            "-o",
            str(program),
        ],
        check=True,
    )
    assert subprocess.check_output([str(program)], text=True).split("\n")[0] == "done"
