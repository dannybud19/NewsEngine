"""``doctor``: what each check says, for every way a service can answer (O-90)."""

from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from newsengine import cli
from newsengine.golive import checks, doctor
from newsengine.golive.checks import Check, Net
from newsengine.providers.http import DEFAULT_USER_AGENT
from tests.conftest import REPO_ROOT
from tests.unit.golive.world import FEED, HOSTS, KEYS, good, net, settings

CHECKS = dict(checks.NET_CHECKS)
KEYED = [n for n in HOSTS if n != "Company feeds"]


def answer(status: int) -> Any:
    return lambda request: httpx.Response(status, text="zzsecret echoed by the server")


async def one(name: str, n: Net, **keys: str | None) -> Check:
    found = await checks.guarded(name, n, CHECKS[name](settings(**keys), n))
    assert len(found) == 1
    return found[0]


@pytest.mark.parametrize("name", HOSTS)
async def test_good_answer(name: str) -> None:
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return good(request)

    c = await one(name, net(handler))
    assert c.level == "ok", c
    assert [r.url.host for r in asked] == [HOSTS[name]]  # one cheap call, to one place
    assert "zzsecret" not in str(asked[0].url)
    if name == "SEC filings":
        assert asked[0].headers["user-agent"] == KEYS["sec_user_agent"]
    else:
        assert asked[0].headers["user-agent"] == DEFAULT_USER_AGENT
    if name == "Claude":
        assert asked[0].method == "GET" and asked[0].url.path == "/v1/models/claude-sonnet-5-5"
        assert "credit" in c.text


@pytest.mark.parametrize("name", KEYED)
@pytest.mark.parametrize("status", [401, 403])
async def test_refused(name: str, status: int) -> None:
    c = await one(name, net(answer(status)))
    assert c.refused and f"HTTP {status}" in c.text and "make setup" in c.then
    assert "make setup" not in c.text  # setup shows only the text
    assert c.level == ("FAIL" if name == "Alpaca" else "warn")


@pytest.mark.parametrize("name", KEYED)
async def test_too_many_requests_is_not_a_bad_key(name: str) -> None:
    c = await one(name, net(answer(429)))
    assert c.level == "warn" and not c.refused and "Wait a minute" in c.text


@pytest.mark.parametrize("name", HOSTS)
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout, 500, 418])
async def test_no_usable_answer(name: str, error: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(error, int):
            return httpx.Response(error)
        raise error("zzsecret https://host/?token=zzsecret", request=request)

    c = await one(name, net(handler))
    assert not c.refused and "zzsecret" not in c.text
    assert c.level == ("FAIL" if name == "Alpaca" else "warn")
    if error is httpx.ConnectError and name != "Company feeds":
        assert "internet connection" in c.text


async def test_a_check_that_hangs_or_breaks_does_not_stop_the_rest() -> None:
    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.Event().wait()
            raise AssertionError

    c = await one("Finnhub", Net(transport=Slow(), timeout_s=0.02))
    assert c.level == "warn" and "No answer in time" in c.text

    async def broken() -> list[Check]:
        raise RuntimeError("zzsecret")

    [c] = await checks.guarded("Alpaca", net(), broken())
    assert c.level == "FAIL" and "RuntimeError" in c.text and "zzsecret" not in c.text


async def test_alpaca_keys_missing_or_half() -> None:
    c = await one("Alpaca", net(), alpaca_api_key_id=None, alpaca_api_secret_key=None)
    assert c.level == "FAIL" and "free key pair" in c.text and "on hold" in c.text
    c = await one("Alpaca", net(), alpaca_api_secret_key=None)
    assert c.level == "FAIL" and "ALPACA_API_SECRET_KEY is empty" in c.text


async def test_alpaca_old_trade_is_fine_and_the_close_is_dated() -> None:
    n = net()
    n.clock.t += timedelta(hours=3)  # type: ignore[attr-defined]  # still a trading session
    c = await one("Alpaca", n)
    assert c.level == "ok" and "previous close from Wed 16 Dec" in c.text


async def test_alpaca_without_a_dated_close_is_a_warning() -> None:
    body = {"NVDA": {"latestTrade": {"p": 1.0, "t": "2026-12-17T15:29:30Z"}}}
    c = await one("Alpaca", net(lambda r: httpx.Response(200, json=body)))
    assert c.level == "warn" and "no date on the previous close" in c.text


@pytest.mark.parametrize("name", ["Finnhub", "SEC filings", "Claude", "Massive"])
async def test_nothing_is_sent_without_a_key(name: str) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url)

    empty = dict.fromkeys(KEYS)
    c = await one(name, net(never), **empty)
    assert c.level in ("warn", "note") and not c.refused


async def test_sec_placeholder_and_accents_are_caught_before_a_call() -> None:
    line = "NewsEngine your-name your-email@example.com"
    assert (await one("SEC filings", net(), sec_user_agent=line)).level == "warn"
    c = await one("SEC filings", net(), sec_user_agent="NewsEngine José j@example.org")
    assert c.refused and "plain letters" in c.text


async def test_claude_model_the_account_cannot_use() -> None:
    c = await one("Claude", net(answer(404)))
    assert c.level == "warn" and "cannot use claude-sonnet-5-5" in c.text and not c.refused


async def test_feed_that_is_a_web_page_names_the_address() -> None:
    c = await one("Company feeds", net(lambda r: httpx.Response(200, text="<html>hi</html>")))
    assert c.level == "warn" and "https://feeds.example.org/nvda.xml" in c.text
    empty = FEED.replace("<item>", "<!--").replace("</item>", "-->")
    c = await one("Company feeds", net(lambda r: httpx.Response(200, text=empty)))
    assert c.level == "warn" and "no news in it" in c.text


@pytest.mark.parametrize(
    ("ping", "missing", "level", "words"),
    [(False, [], "warn", "IP address"), (True, ["x"], "warn", "db init"), (True, [], "ok", "")],
)
async def test_mongo(
    monkeypatch: pytest.MonkeyPatch, ping: bool, missing: list[str], level: str, words: str
) -> None:
    class Store:
        def __init__(self) -> None:
            self.missing: list[str] = missing

        async def ping(self) -> bool:
            return ping

        async def init(self) -> None: ...

        async def close(self) -> None: ...

    monkeypatch.setattr("newsengine.engine.storage.make_mongo", lambda *a: Store())
    c = await one("MongoDB", net(), mongodb_uri=KEYS["mongodb_uri"])
    assert c.level == level and words in c.text
    assert (await one("MongoDB", net())).level == "note"


# ---------------------------------------------------------------- this computer
def test_folder(tmp_path: Path) -> None:
    assert checks.check_folder(tmp_path, home=tmp_path, mac=True).level == "FAIL"
    repo = tmp_path / "Documents" / "NewsEngine"
    repo.mkdir(parents=True)
    (repo / "config.toml").touch()
    c = checks.check_folder(repo, home=tmp_path, mac=True)
    assert c.level == "warn" and "Documents" in c.text
    assert checks.check_folder(repo, home=tmp_path, mac=False).level == "ok"


def test_env_file(tmp_path: Path) -> None:
    assert checks.check_env_file(tmp_path, {})[0].level == "FAIL"
    env = tmp_path / ".env"
    env.write_text("FINNHUB_API_KEY=zzsecret-a\n")
    env.chmod(0o644)
    assert "chmod 600" in checks.check_env_file(tmp_path, {})[0].text
    env.chmod(0o600)
    name = "FINNHUB_API_KEY"
    assert checks.check_env_file(tmp_path, {name: "zzsecret-a"})[0].level == "ok"
    [c] = checks.check_env_file(tmp_path, {name: "zzsecret-b"})
    assert "FINNHUB_API_KEY" in c.text and "terminal" in c.text and "zzsecret" not in c.text


def test_extras_and_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "make install" in checks.check_extras().text  # to the suite yfinance is not there
    for free, level in ((5_000_000_000, "ok"), (900_000_000, "warn"), (100_000_000, "FAIL")):
        monkeypatch.setattr(
            checks.shutil, "disk_usage", lambda p, f=free: type("U", (), {"free": f})
        )
        assert checks.check_disk(tmp_path / "not" / "yet").level == level


@pytest.mark.parametrize(
    ("state", "level", "words"),
    [
        ("free", "ok", "free"),
        ("ours", "ok", "running now"),
        ("taken", "FAIL", "NE_API__PORT=8788"),
        ("bad", "FAIL", "127.0.0.1"),
    ],
)
def test_port(monkeypatch: pytest.MonkeyPatch, state: str, level: str, words: str) -> None:
    monkeypatch.setattr(checks, "port_state", lambda host, port: state)
    c = checks.check_port(settings())
    assert c.level == level and words in c.text


def test_hours_in_both_zones() -> None:
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    c = checks.check_hours(settings(), now, UTC)
    assert c.level == "ok" and "Mon to Fri, 09:00 to 18:00 Europe/London" in c.text
    c = checks.check_hours(settings(), now, timezone(timedelta(hours=8), "WITA"))
    assert c.level == "note" and "(WITA) that is 17:00 to 02:00" in c.text


def test_his_own_settings_go_in_env_not_in_config_toml(clean_env: Path) -> None:
    """The lines README gives: ``git pull`` never touches ``.env``."""
    (clean_env / "config.toml").write_text((REPO_ROOT / "config.toml").read_text())
    readme = (REPO_ROOT / "README.md").read_text()
    lines = [x for x in readme.splitlines() if re.match(r"NE_\w+=", x)]
    assert len(lines) == 4
    (clean_env / ".env").write_text("\n".join(lines))
    s = cli.read_settings(None)
    assert (s.price.trigger_pct, s.quiet_hours.start, s.quiet_hours.end) == (5, "10:00", "17:00")
    assert s.summariser.monthly_budget_usd == 5 and len(s.symbols) == 5


def test_the_port_line_works_in_env(clean_env: Path) -> None:
    (clean_env / ".env").write_text("NE_API__PORT=8788\n")
    assert cli.read_settings(None).api.port == 8788


# ---------------------------------------------------------------- the command
@pytest.fixture
def ready_folder(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (clean_env / "config.toml").touch()
    names = [n for n in KEYS if n != "mongodb_uri"]
    (clean_env / ".env").write_text("".join(f"{n.upper()}='{KEYS[n]}'\n" for n in names))
    (clean_env / ".env").chmod(0o600)
    monkeypatch.setattr(checks, "port_state", lambda host, port: "free")
    return clean_env


async def test_doctor_says_ready(ready_folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        feed = "nvidia" in request.url.host or "apple" in request.url.host
        feed = feed or "amazon" in request.url.host
        return httpx.Response(200, text=FEED) if feed else good(request)

    assert await doctor.main(net=net(handler)) == 0
    out = capsys.readouterr()
    assert "Ready. Worth a look: Extras." in out.out  # yfinance is hidden from the suite
    assert "Prices for 5 stocks" in out.out and "All 3 addresses" in out.out
    assert "zzsecret" not in (out.out + out.err).lower()


@pytest.mark.parametrize("status", [401, 403, 429, 500])
async def test_doctor_never_prints_a_key(
    ready_folder: Path, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    assert await doctor.main(net=net(answer(status))) == (0 if status == 429 else 1)
    out = capsys.readouterr()
    assert ("Not ready. Fix first: Alpaca." in out.out) == (status != 429)
    assert "zzsecret" not in (out.out + out.err).lower()


async def test_doctor_offline_calls_nobody(
    ready_folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url)

    assert await doctor.main(offline=True, net=net(never)) == 0
    assert "were not tested" in capsys.readouterr().out


def test_doctor_names_a_bad_setting_without_its_value(
    ready_folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with (ready_folder / ".env").open("a") as f:
        f.write('FINNHUB_API_KEY="zzsecret with space"\n')  # pragma: allowlist secret
    assert cli.main(["doctor", "--offline"]) == 1
    out = capsys.readouterr()
    assert "FINNHUB_API_KEY" in out.out and "paste it again" in out.out
    assert "zzsecret" not in out.out + out.err
    assert os.listdir(ready_folder).count(".env") == 1
