"""``setup`` asks, tests, saves; and never shows a key (O-90)."""

from __future__ import annotations

import getpass
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from newsengine.golive import checks, setup
from newsengine.golive.checks import Net
from newsengine.golive.envfile import read_env
from newsengine.golive.service import Mac
from newsengine.golive.setup import STEPS, Setup
from tests.conftest import REPO_ROOT
from tests.unit.golive.world import good, net

ALPACA, SEC, FINNHUB = STEPS[0], STEPS[1], STEPS[2]


class Person:
    """Types the given answers, in order, and remembers everything that was shown."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.shown: list[str] = []

    def type(self, prompt: str) -> str:
        self.shown.append(prompt)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    @property
    def screen(self) -> str:
        return "\n".join(self.shown)


def make(folder: Path, who: Person, n: Net | None = None, *, offline: bool = False) -> Setup:
    return Setup(
        folder / ".env",
        n or net(),
        offline=offline,
        ask=who.type,
        ask_hidden=who.type,
        say=who.shown.append,
    )


def refuse(*bad: str) -> Callable[[httpx.Request], httpx.Response]:
    """Refuses these keys, whatever header they come in."""

    def handler(request: httpx.Request) -> httpx.Response:
        if any(b in request.headers.values() for b in bad):
            return httpx.Response(401)
        return good(request)

    return handler


@pytest.fixture
def folder(clean_env: Path) -> Path:
    (clean_env / "config.toml").touch()
    (clean_env / ".env.example").write_text((REPO_ROOT / ".env.example").read_text())
    return clean_env


async def test_new_keys_are_tested_and_saved_in_a_private_file(folder: Path) -> None:
    who = Person(" zzkey-id ", "zzkey-secret")
    await make(folder, who).step(ALPACA)
    env = folder / ".env"
    saved = read_env(env)
    assert saved["ALPACA_API_KEY_ID"] == "zzkey-id"  # spaces from the paste are gone
    assert saved["ALPACA_API_SECRET_KEY"] == "zzkey-secret"  # pragma: allowlist secret
    assert "SEC_USER_AGENT" not in saved  # the example's made-up name is not copied
    assert "# storage" in env.read_text()  # but its notes are
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert "Saved." in who.screen and "zzkey" not in who.screen


async def test_enter_keeps_what_is_there(folder: Path) -> None:
    (folder / ".env").write_text("FINNHUB_API_KEY=zzold\nMINE=1\n")
    who = Person("")
    await make(folder, who).step(FINNHUB)
    assert (folder / ".env").read_text() == "FINNHUB_API_KEY=zzold\nMINE=1\n"
    assert "Already saved" in who.screen and "zzold" not in who.screen


async def test_a_refused_key_is_not_saved_unless_asked(folder: Path) -> None:
    n = net(refuse("zzbad"))
    who = Person("zzbad", "", "zzgood")
    await make(folder, who, n).step(FINNHUB)
    assert read_env(folder / ".env")["FINNHUB_API_KEY"] == "zzgood"  # pragma: allowlist secret
    assert "refused" in who.screen and "zz" not in who.screen
    assert "Testing..." in who.screen and "make setup" not in who.screen

    who = Person("zzbad", "", "")  # gives up: the old one stays
    await make(folder, who, n).step(FINNHUB)
    assert read_env(folder / ".env")["FINNHUB_API_KEY"] == "zzgood"  # pragma: allowlist secret

    who = Person("zzbad", "keep")
    await make(folder, who, n).step(FINNHUB)
    assert read_env(folder / ".env")["FINNHUB_API_KEY"] == "zzbad"  # pragma: allowlist secret


@pytest.mark.parametrize("status", [429, 500])
async def test_a_key_that_could_not_be_judged_is_saved(folder: Path, status: int) -> None:
    who = Person("zznew")
    await make(folder, who, net(lambda r: httpx.Response(status))).step(FINNHUB)
    assert read_env(folder / ".env")["FINNHUB_API_KEY"] == "zznew"  # pragma: allowlist secret


async def test_odd_paste_is_asked_again(folder: Path) -> None:
    who = Person("zz two words", "zz\u200bhidden", "zzgood")
    await make(folder, who).step(FINNHUB)
    assert read_env(folder / ".env")["FINNHUB_API_KEY"] == "zzgood"  # pragma: allowlist secret
    assert who.screen.count("Paste it again") == 2 and "zz" not in who.screen


async def test_half_a_pair_changes_nothing(folder: Path) -> None:
    who = Person("zzid", "")
    await make(folder, who).step(ALPACA)
    assert not (folder / ".env").exists() and "Both parts" in who.screen


async def test_sec_line_from_name_and_email(folder: Path) -> None:
    (folder / ".env").write_text('SEC_USER_AGENT="NewsEngine your-name your-email@example.com"\n')
    who = Person("José B", "Jo B", "nonsense", "jo@example.org")
    await make(folder, who).step(SEC)
    assert read_env(folder / ".env")["SEC_USER_AGENT"] == "NewsEngine Jo B jo@example.org"
    questions = [x for x in who.shown if x.startswith("  Your")]
    assert ["name" in q for q in questions] == [True, True, False, False]
    assert all("Enter skips" in q for q in questions)  # the placeholder is not "saved"
    who = Person("Someone Else", "")  # Enter at the email leaves the step as it was
    await make(folder, who).step(SEC)
    assert read_env(folder / ".env")["SEC_USER_AGENT"] == "NewsEngine Jo B jo@example.org"


async def test_a_broken_saved_key_can_be_replaced(folder: Path) -> None:
    broken = 'MASSIVE_API_KEY="a b"\nFINNHUB_API_KEY="c d"\n'  # pragma: allowlist secret
    (folder / ".env").write_text(broken)
    who = Person("zzgood")
    s = make(folder, who)
    s.settings({})
    await s.step(FINNHUB)
    saved = read_env(folder / ".env")
    assert (saved["MASSIVE_API_KEY"], saved["FINNHUB_API_KEY"]) == ("a b", "zzgood")


async def test_offline_sends_nothing(folder: Path) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url)

    who = Person("zznew")
    await make(folder, who, net(never), offline=True).step(FINNHUB)
    assert "not tested" in who.screen


# ---------------------------------------------------------------- the whole command
@pytest.fixture
def typed(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Person]:
    def use(*answers: str) -> Person:
        who = Person(*answers)
        monkeypatch.setattr("builtins.input", who.type)
        monkeypatch.setattr(setup, "hidden", who.type)
        linux = Mac("linux", folder)  # never this computer's own launchctl
        monkeypatch.setattr("newsengine.golive.service.Mac", lambda: linux)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(checks, "port_state", lambda host, port: "free")
        return who

    return use


async def test_whole_run_then_stop_halfway(
    typed: Callable[..., Person], folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / ".env").write_text("NE_API__PORT=8790\n")
    typed("zzid", "zzsecretkey", "Jo B", "jo@example.org", "", "", "", "")
    assert await setup.main(net=net()) == 0  # Alpaca alone is enough
    out = capsys.readouterr().out
    assert "Ready. Worth a look" in out and "make run" in out and "127.0.0.1:8790/ui/" in out
    assert "zz" not in out

    typed("", "")  # then Ctrl-D at the third question
    assert await setup.main(net=net()) == 1
    assert "What was saved stays" in capsys.readouterr().out
    assert read_env(folder / ".env")["ALPACA_API_KEY_ID"] == "zzid"


async def test_not_ready_without_alpaca(
    typed: Callable[..., Person], capsys: pytest.CaptureFixture[str]
) -> None:
    typed(*[""] * 6)
    assert await setup.main(net=net()) == 1
    assert "Not ready" in capsys.readouterr().out


async def test_refuses_without_a_terminal_or_in_another_folder(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert await setup.main(net=net()) == 1
    assert "in a terminal" in capsys.readouterr().out
    (folder / "config.toml").unlink()
    assert await setup.main(net=net()) == 1
    assert "NewsEngine folder" in capsys.readouterr().out


def test_never_falls_back_to_showing_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def shown(prompt: str) -> str:
        import warnings

        warnings.warn("Can not control echo", getpass.GetPassWarning, stacklevel=2)
        return "zz"

    monkeypatch.setattr(getpass, "getpass", shown)
    with pytest.raises(getpass.GetPassWarning):
        setup.hidden("Key: ")
