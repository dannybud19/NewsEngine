"""scripts/mac/newsengine.5s.py: the text it gives SwiftBar. Its look on a Mac is not tested."""

from __future__ import annotations

import ast
import importlib.util
import itertools
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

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
        "reason_status": "fallback",
        "cause": "none",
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


def test_how_far_back_it_asks(bar: ModuleType, engine: Engine, show: Any) -> None:
    show()
    assert engine.since == [NOW - bar.REACH] * 2
    engine.since.clear()
    bar.mark_seen((NOW - timedelta(days=5)).isoformat())
    show()
    assert engine.since[0] == NOW - timedelta(days=5)
    engine.since.clear()
    bar.mark_seen((NOW - timedelta(days=50)).isoformat())
    show()
    assert engine.since[0] == NOW - timedelta(days=7)


def test_first_use_shows_a_day_not_the_history(engine: Engine, show: Any) -> None:
    engine.alerts = [
        alert(
            "old", 60 * 50, "digest", delivered={"digest": (NOW - timedelta(days=2)).isoformat()}
        ),
        alert("late", 60 * 50, "digest", delivered={"digest": NOW.isoformat()}),  # after a sleep
        alert("new", 60, "digest"),
    ]
    out = "\n".join(show())
    assert "Reason of new." in out and "Reason of late." in out and "Reason of old." not in out


def test_news_of_a_long_sleep_is_shown_until_seen(
    bar: ModuleType, engine: Engine, show: Any
) -> None:
    """Lid shut Thu 24 Dec 18:20, chip ban Fri 10:00, lid open Sat 12:00."""
    bar.mark_seen("2026-12-24T18:15:00Z")
    ban = {"created_at": "2026-12-25T10:00:00Z", "deferred": True, "tickers": ["NVDA"]}
    engine.now = datetime(2026, 12, 26, 12, 1, tzinfo=UTC)
    brought = {"digest": "2026-12-26T12:00:30Z"}
    engine.alerts = [alert("ban", 0, "digest_priority", **ban, delivered=brought)]
    out = show()
    assert out[0].startswith("NVDA ▼4.5% |") and any(x.startswith("Reason of ban.") for x in out)
    bar.mark_seen(engine.now.isoformat())
    assert "Nothing new." in show()
    engine.now = datetime(2026, 12, 28, 9, 1, tzinfo=UTC)
    assert "Nothing new." in show()
    # Marked before the lid was shut on Friday evening, but found only at the wake
    bar.mark_seen("2026-12-25T18:00:00Z")
    engine.now = datetime(2026, 12, 26, 12, 1, tzinfo=UTC)
    assert any(x.startswith("Reason of ban.") for x in show())


def test_a_row_seen_before_its_digest_does_not_come_back(
    bar: ModuleType, engine: Engine, show: Any
) -> None:
    engine.alerts = [alert("al_night", 90, "digest_priority", deferred=True)]
    [seen] = [x for x in show() if x.startswith("Mark seen")]
    assert 'param3="al_night"' in seen
    bar.mark_seen(NOW.isoformat(), "al_night")
    engine.now += timedelta(minutes=5)
    engine.alerts[0]["delivered"] = {"digest": engine.now.isoformat()}
    assert "Nothing new." in show()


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
        alert(
            "all",
            5,
            kind="market_wide",
            members=["AAPL", "MSFT", "NVDA"],
            tickers=["AAPL", "MSFT", "NVDA"],
        ),
    ]
    out = show()
    assert out[0].startswith("AAPL +2 up to ▼4.5% +1 |")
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
            found["items"][0]["one_line"] = "The digest's other headline"
        return found

    monkeypatch.setattr(bar, "get", get)
    out = show()
    assert "Price alerts on hold: no price yet." in out
    assert any(x.startswith("Reason of work. |") for x in out)  # the alert's words, as the page
    assert not any("other headline" in x for x in out)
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


PAGE = """
import * as t from "./text.js";
let input = "";
for await (const part of process.stdin) input += part;
const { now, alerts } = JSON.parse(input);
console.log(JSON.stringify(alerts.map((a) => {
  const m = t.alertMove(a, now);
  const number = m.value === null ? "" : t.pct(m.value);
  const rest = m.value === null ? "" : m.rest;
  const move = [number, m.unit, rest].filter(Boolean).join(" ");
  return [t.shortSymbols(a), t.upTo(a), move, t.why(a).text];
})));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the page's own code")
def test_says_what_the_page_says(bar: ModuleType) -> None:
    """The same alerts through the page's text.js and through this script."""
    alerts = [
        alert(
            "a",
            ago,
            move_pct=day,
            move_prev_close_pct=2.2,
            move_since_news_pct=news,
            ladder_level=level,
            kind=kind,
            reference_type=ref,
            reason_status=status,
            story_id=story,
            cause=cause,
            members=["AAPL", "MSFT", "NVDA"] if kind == "market_wide" else [],
            direction="down",
            reason=reason,
        )
        for day, news, level, kind, ref, status, (story, cause), reason, ago in itertools.product(
            [-6.5, 0.04],
            [None, 0.0, 1.3, -2.0],
            [None, 4],
            ["early_move", "price_only", "market_wide"],
            ["prev_regular_close", "session_close"],
            ["fallback", "pending", "summarised", "no_catalyst"],
            [(None, None), ("s", None), ("s", "none"), ("s", "likely")],
            ["", "Likely cause: Weak forecast", "Weak forecast"],
            [5, 60 * 24],
        )
    ]
    alerts.append(alert("stale", 5, price_stale=True))
    ui = REPO_ROOT / "src" / "newsengine" / "api" / "ui"
    done = subprocess.run(
        ["node", "--input-type=module", "-e", PAGE],
        cwd=ui,
        input=json.dumps({"now": NOW.isoformat(), "alerts": alerts}),
        capture_output=True,
        text=True,
        check=True,
    )
    for a, page in zip(alerts, json.loads(done.stdout), strict=True):
        ours = [bar.name(a), bar.up_to(a).strip(), bar.move(a, NOW)[1], bar.said(a, {})]
        if a["price_stale"]:
            ours[1] = page[1]
        assert ours == page, a


def test_a_price_step_shows_the_fall_of_the_day(engine: Engine, show: Any) -> None:
    """A 6.5% fall read "MSFT 0.0%" because the price had turned a little after the story."""
    fall = {"move_pct": -6.5, "move_since_news_pct": 0.02, "ladder_level": 4}
    engine.alerts = [alert("x", 30, tickers=["MSFT"], **fall)]
    out = show()
    assert out[0].startswith("MSFT ▼6.5% |") and any("MSFT -6.5% today |" in x for x in out)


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
