"""``newsengine score-news``: is the second opinion worth switching on? [D-13, O-96]

Every labelled headline runs the real way (relevance, clusterer, score) as if two major
newsrooms carried it, first by the rules alone, then with Claude's answer where the engine
would ask for one. Two sets:

- ``fresh.jsonl``: written before anybody looked at how the rules do on it. **Never tune the
  rules on it**, or it stops showing anything. What Claude finds is
  judged on this set only.
- ``headlines.jsonl``: the rules were tuned on most of it, so they look near perfect there.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from newsengine.clock import Clock, SystemClock
from newsengine.cluster import Clusterer, HashingEmbedder
from newsengine.config import DEFAULT_TICKERS, ClusteringSettings, Settings
from newsengine.localdb import LocalDB
from newsengine.models import NewsItem, Story
from newsengine.news.normalise import to_article
from newsengine.news.relevance import RelevanceGate
from newsengine.scoring.score import judge
from newsengine.store.memory import InMemoryStore
from newsengine.summarise.second_opinion import SecondOpinion

HEADLINES = Path("tests/fixtures/news_judgement")
FRESH, TUNED = "fresh.jsonl", "headlines.jsonl"
AT_ONCE = 5
MIN_RECOVERED = 5
MIN_PRECISION = 0.80
MAX_FAILED = 0.10
MAX_LOST = 2  # right alerts of the rules that Claude may take away, per set


@dataclass
class Row:
    label: bool
    rules: bool  # the rules alone would interrupt
    claude: bool  # the rules with Claude's answer would
    ask: bool  # the engine would ask Claude about it


@dataclass(frozen=True)
class Score:
    precision: float
    recall: float
    missed: int
    wrong: int


def score(pairs: list[tuple[bool, bool]]) -> Score:
    """``(label, says interrupt)`` pairs."""
    hits = sum(a and b for a, b in pairs)
    wrong = sum(b and not a for a, b in pairs)
    missed = sum(a and not b for a, b in pairs)
    return Score(hits / max(1, hits + wrong), hits / max(1, hits + missed), missed, wrong)


async def judge_row(
    i: int, r: dict[str, Any], cfg: Settings, clock: Clock, so: SecondOpinion, *, call: bool
) -> Row:
    label, ticker, now = bool(r["interrupt"]), str(r["ticker"]), clock.now()
    item = NewsItem(
        provider="score",
        url=f"https://www.reuters.com/{r['split']}/{i}",
        headline=r["headline"],
        outlet_label="Reuters",
        published_at=now,
        first_seen_at=now,
        tickers=(ticker,),
    )
    article = to_article(item, clock)
    if article is None or ticker not in RelevanceGate(DEFAULT_TICKERS).primary_tickers(item):
        return Row(label, False, False, False)
    clusterer = Clusterer(
        InMemoryStore(),
        HashingEmbedder(),
        ClusteringSettings(),
        clock,
        aliases={t.symbol: [t.company, *t.aliases] for t in DEFAULT_TICKERS},
        executives={t.symbol: t.executives for t in DEFAULT_TICKERS},
        refine=so.refine,
    )

    def verdict() -> tuple[Story, bool]:
        [story] = clusterer.stories(ticker)
        story.tier1_outlets_30m, story.weighted_outlets_30m = 2, 2.0
        return story, judge(story, cfg).critical

    await clusterer.ingest([article])
    story, rules = verdict()
    members = clusterer.members(story.id)
    row = Row(label, rules, rules, so.eligible(story, members, urgent=rules))
    if call and (ask := so.ask(story, members, urgent=rules)) is not None:
        await ask.task
        await clusterer.reconsider(story.id)
        row.claude = verdict()[1]
    return row


async def run(name: str, cfg: Settings, clock: Clock, so: SecondOpinion, call: bool) -> list[Row]:
    lines = (HEADLINES / name).read_text(encoding="utf-8").splitlines()
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(i: int, line: str) -> Row:
        async with gate:
            return await judge_row(i, json.loads(line), cfg, clock, so, call=call)

    return list(await asyncio.gather(*(one(i, line) for i, line in enumerate(lines))))


def lost(rows: list[Row]) -> int:
    return sum(r.label and r.rules and not r.claude for r in rows)


def table(title: str, rows: list[Row], *, claude: bool) -> list[str]:
    a = score([(r.label, r.rules) for r in rows])
    b = score([(r.label, r.claude) for r in rows])
    recovered = sum(r.label and r.claude and not r.rules for r in rows)
    added = sum(not r.label and r.claude and not r.rules for r in rows)
    found = [
        ("", "rules", "rules + Claude"),
        ("precision", f"{a.precision:.2f}", f"{b.precision:.2f}"),
        ("recall", f"{a.recall:.2f}", f"{b.recall:.2f}"),
        ("missed", str(a.missed), str(b.missed)),
        ("missed, now found", "", str(recovered)),
        ("right alerts lost", "", str(lost(rows))),
        ("false alarms", str(a.wrong), str(b.wrong)),
        ("false alarms added", "", str(added)),
    ]
    lines = [
        f"{k:20}{x:>7}" + (f"{y:>17}" if claude else "")
        for k, x, y in found
        if x or claude or not k
    ]
    return [f"{title} ({len(rows)} headlines)", *lines, ""]


def recommend(rows: list[Row], tuned: list[Row], answers: int) -> str:
    """What it finds: from the fresh set only. What it breaks: from both."""
    asked = sum(r.ask for r in [*rows, *tuned])
    if asked - answers > MAX_FAILED * asked:
        return f"No verdict: only {answers} of {asked} questions got a usable answer. Try again."
    gone = lost(rows), lost(tuned)
    if max(gone) > MAX_LOST:
        return f"Leave it off: it takes away {sum(gone)} right alerts of the rules."
    a = score([(r.label, r.rules) for r in rows])
    b = score([(r.label, r.claude) for r in rows])
    found = a.missed - b.missed
    if found >= MIN_RECOVERED and b.precision >= max(MIN_PRECISION, a.precision - 0.05):
        return (
            f"Worth switching on: it finds {found} of the {a.missed} missed events and stays "
            "precise.\nSet `enabled = true` under [second_opinion] in config.toml, then restart."
        )
    return f"Leave it off: it finds {found} of the {a.missed} missed events, precision " + (
        f"{a.precision:.2f} becomes {b.precision:.2f}."
    )


async def score_news(
    settings: Settings,
    *,
    with_claude: bool = False,
    client: Any = None,
    confirm: Callable[[str], str] = input,
    clock: Clock | None = None,
) -> int:
    if not (HEADLINES / FRESH).is_file():
        print(f"score-news: {HEADLINES} not found (run it from the repo)")
        return 2
    clock = clock or SystemClock()
    data = settings.second_opinion.model_dump()
    data.update(daily_budget_usd=1.0, max_calls_per_day=2000, retry_attempts=3, timeout_s=30.0)
    cfg = settings.model_copy(
        update={"second_opinion": type(settings.second_opinion).model_validate(data)}
    )
    db = LocalDB(":memory:")  # this run's own counters: a test must not use up today's budget
    so = SecondOpinion(cfg, clock, db, client=client)
    try:
        fresh, tuned = [await run(n, cfg, clock, so, False) for n in (FRESH, TUNED)]
        if with_claude and so.disabled_reason:
            print("No Claude key yet (`make setup`), so this is the rules alone.\n")
            with_claude = False
        asked = sum(r.ask for r in [*fresh, *tuned])
        if with_claude:
            most = asked * so.budget.estimate_usd
            question = f"Ask {so.cfg.model} about {asked} headlines for at most ${most:.2f}? [y/N] "
            try:
                with_claude = confirm(question).strip().lower() in ("y", "yes")
            except EOFError:
                with_claude = False
            print("" if with_claude else "Nothing spent. The rules alone:\n")
        if with_claude:
            fresh = await run(FRESH, cfg, clock, so, True)
            tuned = await run(TUNED, cfg, clock, so, True)
            verdict = recommend(fresh, tuned, so.answers)
        lines = table("New wording, never used to tune the rules", fresh, claude=with_claude)
        lines += table("Wording the rules were tuned on", tuned, claude=with_claude)
        if with_claude:
            lines += [
                f"Cost: ${so.budget.usd_today():.4f}. {so.answers} of {asked} questions answered"
                + (f", last error: {so.last_error}." if so.last_error else "."),
                verdict,
            ]
        lines.append(
            "Each headline counts as if two major newsrooms carried it. On a real day fewer do, "
            "so\nexpect a smaller gain."
        )
        print("\n".join(lines))
    finally:
        await so.aclose()
        db.close()
    return 0
