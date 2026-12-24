"""``newsengine score-news`` with a stand-in client [O-96]."""

from __future__ import annotations

import json
from typing import Any

import pytest

from newsengine.config import Settings
from newsengine.replay.score_news import FRESH, HEADLINES, TUNED, score_news
from tests.conftest import REPO_ROOT
from tests.fakes.opinions import FakeClaude


def labels() -> dict[str, Any]:
    """The perfect answer to every labelled headline."""
    rows = [
        json.loads(line)
        for name in (FRESH, TUNED)
        for line in (REPO_ROOT / HEADLINES / name).read_text("utf-8").splitlines()
    ]
    return {
        json.dumps(r["headline"]): {
            "about_company": r["interrupt"],
            "event_type": r["type"],
            "happened": r["interrupt"],
        }
        for r in rows
    }


async def run(capsys: Any, monkeypatch: Any, client: Any, say: str = "y", **kw: Any) -> str:
    monkeypatch.chdir(REPO_ROOT)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = Settings(_env_file=None)  # type: ignore[call-arg]
    asked: list[str] = []

    def confirm(question: str) -> str:
        asked.append(question)
        return say

    assert await score_news(cfg, client=client, confirm=confirm, **kw) == 0
    return "".join(asked) + capsys.readouterr().out


async def test_perfect_answers_are_worth_it(capsys: Any, monkeypatch: Any) -> None:
    client = FakeClaude(labels())
    out = await run(capsys, monkeypatch, client, with_claude=True)
    assert f"about {len(client.calls)} headlines for at most $0.0" in out
    assert "Worth switching on" in out and "missed events and stays precise" in out
    assert f"{len(client.calls)} of {len(client.calls)} questions answered" in out
    assert "Cost: $0.0" in out


async def test_taking_right_alerts_away_is_never_worth_it(capsys: Any, monkeypatch: Any) -> None:
    """It finds every missed event of the fresh set, but calls the tuned set's events talk."""
    answers = labels()
    for line in (REPO_ROOT / HEADLINES / TUNED).read_text("utf-8").splitlines():
        answers[json.dumps(json.loads(line)["headline"])]["happened"] = False
    out = await run(capsys, monkeypatch, FakeClaude(answers), with_claude=True)
    assert "right alerts lost" in out and "Leave it off: it takes away" in out


@pytest.mark.parametrize(
    ("client", "verdict"),
    [(FakeClaude(), "Leave it off"), (FakeClaude({"Headlines": "what?"}), "No verdict")],
)
async def test_poor_answers_are_not(
    capsys: Any, monkeypatch: Any, client: Any, verdict: str
) -> None:
    assert verdict in await run(capsys, monkeypatch, client, with_claude=True)


async def test_nothing_is_spent_without_a_yes_or_a_key(capsys: Any, monkeypatch: Any) -> None:
    client = FakeClaude(labels())
    out = await run(capsys, monkeypatch, client, say="", with_claude=True)
    assert "Nothing spent" in out and client.calls == []
    out = await run(capsys, monkeypatch, client)
    assert "rules + Claude" not in out and client.calls == []
    out = await run(capsys, monkeypatch, None, with_claude=True)
    assert "No Claude key yet" in out and "[y/N]" not in out
