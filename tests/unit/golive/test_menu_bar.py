"""scripts/mac/newsengine.5s.py: the text it gives SwiftBar. Its look on a Mac is not tested."""

from __future__ import annotations

import ast
import importlib.util
import itertools
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from newsengine import wording
from newsengine.models import DigestItem, Tier
from tests.conftest import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "mac" / "newsengine.5s.py"
NOW = datetime(2026, 12, 17, 15, 30, tzinfo=UTC)  # a Thursday


def alert(id_: str, minutes_ago: float, tier: str = "interrupt", **more: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "tier": tier,
        "kind": "price_only",
        "tickers": ["AMZN"],
        "members": [],
        "move_pct": -4.5,
        "move_prev_close_pct": -4.5,
        "move_since_news_pct": None,
        "reference_type": "prev_regular_close",
        "price_stale": False,
        "reason": f"Reason of {id_}.",
        "url": None,
        "deferred": False,
        "delivered": {},
        "created_at": (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z"),
        **more,
    }


class Engine:
    """The four answers the script reads."""

    def __init__(self) -> None:
        self.now = NOW
        self.alerts: list[dict[str, Any]] = []
        self.on_hold = False
        self.since: list[datetime] = []

    def get(self, path: str) -> Any:
        url = urlsplit(path)
        if url.path == "/health":
            return {"now": self.now.isoformat().replace("+00:00", "Z")}
        if url.path == "/state":
            row = {"symbol": "NVDA", "price": 178.5, "move_day_pct": 1.23, "stale": False}
            return [{**row, "ref_provisional": self.on_hold}]
        since = datetime.fromisoformat(parse_qs(url.query)["since"][0])
        self.since.append(since)
        rows = [a for a in self.alerts if datetime.fromisoformat(a["created_at"]) >= since]
        if url.path == "/alerts":
            return {"items": rows}
        assert url.path == "/digest"
        items = [
            DigestItem(
                ticker=a["tickers"][0],
                headline="h",
                one_line=a["reason"],
                alert_id=a["id"],
                tier=Tier(a["tier"]),
                url=a["url"],
            ).model_dump(mode="json")
            for a in rows
            if a["tier"] != "interrupt"
        ]
        return {"items": items}


@pytest.fixture
def bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("NEWSENGINE_SEEN", str(tmp_path / "a b" / "seen"))
    monkeypatch.delenv("NEWSENGINE_URL", raising=False)
    spec = importlib.util.spec_from_file_location("menu_bar", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def engine(bar: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Engine:
    e = Engine()
    monkeypatch.setattr(bar, "get", e.get)
    return e


@pytest.fixture
def show(bar: ModuleType, capsys: pytest.CaptureFixture[str]) -> Any:
    def run() -> list[str]:
        bar.main()
        return capsys.readouterr().out.splitlines()

    return run


def test_mark_stays_until_seen(bar: ModuleType, engine: Engine, show: Any) -> None:
    assert show()[0] == "●"
    engine.alerts = [alert("one", 0.5)]
    out = show()
    assert out[0].startswith("AMZN ▼4.5% Reason of one. |")
    assert any(x.startswith("Reason of one. |") for x in out)  # the engine's words, unchanged
    engine.now += timedelta(hours=3)
    out = show()
    assert out[0].startswith("AMZN ▼4.5% |")  # the text goes, the mark does not
    [seen] = [x for x in out if x.startswith("Mark seen")]
    assert f'bash="{SCRIPT}" param1=seen' in seen
    at = seen.split("param2=")[1].split()[0]
    engine.now += timedelta(seconds=4)
    engine.alerts.append(
        alert("two", 0, tickers=["NVDA"]) | {"created_at": engine.now.isoformat()}
    )  # came between drawing the menu and the click
    bar.mark_seen(at)
    assert show()[0].startswith("NVDA ▼4.5%")
    bar.mark_seen(engine.now.isoformat())
    assert show()[0] == "●"


def test_since_is_sent_and_is_at_most_a_day_or_the_weekend(
    bar: ModuleType, engine: Engine, show: Any
) -> None:
    show()
    assert engine.since == [NOW - timedelta(hours=24)] * 2
    engine.now = datetime(2026, 12, 21, 12, tzinfo=UTC)  # a Monday
    engine.since.clear()
    show()
    assert engine.since[0] == engine.now - timedelta(hours=72)
    bar.mark_seen((engine.now - timedelta(hours=1)).isoformat())
    engine.since.clear()
    show()
    assert engine.since[0] == engine.now - timedelta(hours=1)
    bar.mark_seen((engine.now + timedelta(days=9)).isoformat())  # another clock: the demo's
    engine.since.clear()
    show()
    assert engine.since[0] == engine.now - timedelta(hours=72)


def test_held_back_rows(engine: Engine, show: Any) -> None:
    engine.alerts = [
        alert("work", 90, "digest_priority", tickers=["MSFT"]),
        alert("night", 30, "digest_priority", tickers=["AAPL"], deferred=True),
        *(alert(f"q{i}", 60 + i, "digest") for i in range(7)),
    ]
    out = show()
    assert out[0].startswith("MSFT ▼4.5% |")  # held back overnight is only counted
    assert "Held back" in out and "Quieter" in out
    assert any(x.startswith("Reason of night.") for x in out)
    assert any(x.startswith("and 2 more") for x in out)
    engine.alerts = engine.alerts[1:]
    assert show()[0] == "● 8"
    engine.alerts[0]["delivered"] = {"digest": NOW.isoformat()}  # the 09:00 digest brought it
    assert show()[0].startswith("AAPL ▼4.5% |")


def test_dead_price_and_group_and_hold(engine: Engine, show: Any) -> None:
    engine.on_hold = True
    assert show()[0] == "○"
    engine.alerts = [
        alert("old", 9, price_stale=True),
        alert("all", 5, members=["AAPL", "MSFT", "NVDA"], tickers=["AAPL", "MSFT", "NVDA"]),
    ]
    out = show()
    assert out[0].startswith("AAPL +2 ▼4.5% +1 |")
    assert any("AMZN no live price |" in x for x in out)
    assert any(x.startswith("Price alerts on hold") for x in out)


def test_prints_the_engines_own_words_when_it_sends_them(
    bar: ModuleType, engine: Engine, show: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine.alerts = [alert("work", 90, "digest_priority")]
    told: dict[str, Any] = {"on_hold": True, "why": "Price alerts on hold: no price yet."}

    def get(path: str) -> Any:
        found = engine.get(path)
        if path == "/health":
            found["price_alerts"] = told
        if path.startswith("/digest"):
            found["items"][0]["move_text"] = "-4.5% since the news"
        return found

    monkeypatch.setattr(bar, "get", get)
    out = show()
    assert "Price alerts on hold: no price yet." in out
    assert any("AMZN -4.5% since the news |" in x for x in out)
    told["why"] = None
    engine.on_hold = True
    assert not any("on hold" in x for x in show())  # the engine's answer wins


def test_hostile_headline_stays_one_plain_line(engine: Engine, show: Any) -> None:
    engine.alerts = [
        alert(
            "x",
            0.1,
            reason='--evil\n---\nx | bash="/bin/sh" \u202e\x1b[31m',
            url='javascript:alert(1)//https://a"',
        ),
        alert("y", 5, url='https://a.example/p?q="x" | bash=/bin/sh'),
    ]
    out = show()
    assert not any(" bash=" in x.split("|", 1)[1] for x in out if "|" in x and "Mark" not in x)
    assert not any("\u202e" in x or "\x1b" in x or "javascript" in x for x in out)
    assert any(x.endswith("href=https://a.example/p?q=%22x%22%20%7C%20bash=/bin/sh") for x in out)
    assert sum(x.startswith("evil --- x / bash") for x in out) == 1


def test_follows_the_port_in_env(bar: ModuleType, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    assert bar.port(env) == "8787"
    env.write_text("FINNHUB_API_KEY=8\n# NE_API__PORT=1\nNE_API__PORT='8790'\n")
    assert bar.port(env) == "8790"


def test_engine_off(
    bar: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def gone(path: str) -> Any:
        raise ConnectionRefusedError

    monkeypatch.setattr(bar, "get", gone)
    bar.main()
    out = capsys.readouterr().out
    assert out.startswith("NE off") and "make service" in out


def test_move_says_what_wording_says(bar: ModuleType) -> None:
    moves = [None, -4.5, -0.04, 0.0, 0.04, 1.2, 0.25]
    for day, news, early in itertools.product(moves, moves, [False, True]):
        a = {"move_pct": day, "move_since_news_pct": news, "kind": "early_move" if early else "x"}
        assert bar.move(a)[1] == wording.move_text(day, news, early_move=early)


def test_reads_the_fields_the_engine_sends(bar: ModuleType) -> None:
    from newsengine.models import Alert

    used = {
        n.args[0].value
        for n in ast.walk(ast.parse(SCRIPT.read_text()))
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "get"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id in ("a", "newest")
        and isinstance(n.args[0], ast.Constant)
    }
    assert used and used <= set(Alert.model_fields)


def test_runs_on_the_macs_python() -> None:
    ast.parse(SCRIPT.read_text(), feature_version=(3, 9))
    assert SCRIPT.stat().st_mode & 0o111
