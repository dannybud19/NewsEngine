"""How well the rules judge real-style headlines, with floors that may only go up
[O-83, council A3 and A4].

``tests/fixtures/news_judgement/headlines.jsonl`` holds labelled headlines for the five
companies, paraphrased from how newsrooms word such news. ``interrupt`` says whether the news
may push at a flat price once two newsrooms carry it. Three splits:

- ``dev`` and ``held``: written before anybody read the rules, halved by a hash of the text.
  The rules were tuned on ``dev`` only. One author wrote headlines and rules, so ``held``
  shows the rules are not fitted to single lines, not how they do on wording nobody thought
  of. On 203 real newsroom titles, scored once before tuning, precision was 0.85 and recall
  0.43 (the old rules: 0.59 and 0.22).
- ``newsroom``: the kinds of wording those real titles added. The rules were tuned on them.

Each headline runs the real way: normalise, relevance, clusterer, score.
"""

from __future__ import annotations

import json
from functools import cache
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.cluster import Clusterer, HashingEmbedder
from newsengine.config import DEFAULT_TICKERS, ClusteringSettings, Settings
from newsengine.models import NewsItem, Story
from newsengine.news.normalise import to_article
from newsengine.news.relevance import RelevanceGate
from newsengine.scoring.score import NewsVerdict, judge
from newsengine.store.memory import InMemoryStore
from tests.conftest import REPO_ROOT
from tests.unit.cluster.helpers import T0

CFG = Settings(_env_file=None)
GATE = RelevanceGate(DEFAULT_TICKERS)
DIGEST_FROM = CFG.scoring.digest_news


@cache
def rows() -> list[dict[str, Any]]:
    text = (REPO_ROOT / "tests/fixtures/news_judgement" / "headlines.jsonl").read_text(
        encoding="utf-8"
    )
    return [json.loads(line) for line in text.splitlines()]


def clusterer(clock: FakeClock) -> Clusterer:
    """Wired as the engine does it."""
    return Clusterer(
        InMemoryStore(),
        HashingEmbedder(),
        ClusteringSettings(),
        clock,
        aliases={t.symbol: [t.company, *t.aliases] for t in DEFAULT_TICKERS},
        executives={t.symbol: t.executives for t in DEFAULT_TICKERS},
    )


async def judged(ticker: str, headline: str) -> tuple[Story, NewsVerdict] | None:
    """The story and its verdict once two major newsrooms carry it; None if not relevant."""
    clock = FakeClock(T0)
    item = NewsItem(
        provider="test",
        url="https://www.reuters.com/a",
        headline=headline,
        outlet_label="Reuters",
        published_at=T0,
        first_seen_at=T0,
        tickers=(ticker,),
    )
    if ticker not in GATE.primary_tickers(item):
        return None
    article = to_article(item, clock)
    assert article is not None
    cl = clusterer(clock)
    await cl.ingest([article])
    [story] = cl.stories(ticker)
    story.tier1_outlets_30m, story.weighted_outlets_30m = 2, 2.0
    return story, judge(story, CFG)


def test_the_set_is_balanced() -> None:
    for split, size in (("dev", 122), ("held", 112), ("newsroom", 40)):
        part = [r for r in rows() if r["split"] == split]
        assert len(part) == size
        assert 0.35 <= sum(r["interrupt"] for r in part) / size <= 0.6
        assert {r["ticker"] for r in part} == {t.symbol for t in DEFAULT_TICKERS}


@pytest.mark.parametrize(
    ("split", "precision", "recall", "types"),
    [("dev", 0.98, 0.98, 0.98), ("held", 0.95, 0.93, 0.95), ("newsroom", 0.95, 0.95, 0.0)],
)
async def test_minimum_scores(split: str, precision: float, recall: float, types: float) -> None:
    hits = wrong = missed = typed = right = 0
    bad = []
    for r in (r for r in rows() if r["split"] == split):
        out = await judged(r["ticker"], r["headline"])
        pushes = out is not None and out[1].critical
        hits += pushes and r["interrupt"]
        wrong += pushes and not r["interrupt"]
        missed += r["interrupt"] and not pushes
        if pushes != r["interrupt"]:
            bad.append(r["headline"])
        if r["group"] != "lookalike":
            typed += 1
            right += out is not None and out[0].event_type.value == r["type"]
    assert hits / (hits + wrong) >= precision, bad
    assert hits / (hits + missed) >= recall, bad
    assert right / typed >= types


async def test_a_denial_is_digested_not_pushed_and_not_silent() -> None:
    critical = {"exec_exit", "guidance", "gov_action", "takeover_target"}
    seen = 0
    for r in (r for r in rows() if r["group"] == "denial"):
        out = await judged(r["ticker"], r["headline"])
        assert out is not None
        story, v = out
        assert not v.critical and not v.heavy, r["headline"]
        if story.event_type.value in critical:
            seen += 1
            assert story.flags == ["denial"] and v.n >= DIGEST_FROM, r["headline"]
    assert seen >= 9


@pytest.mark.parametrize(
    ("ticker", "headline"),
    [
        ("NVDA", "Nvidia-backed CoreWeave cuts full-year forecast"),
        ("NVDA", "Intel CEO resigns, Nvidia shares steady"),
        ("NVDA", "AMD hit by US export curbs as Nvidia gains share"),
        ("AAPL", "Foxconn trims outlook as Apple orders soften"),
        ("GOOGL", "YouTube CEO Neal Mohan steps down"),
    ],
)
async def test_another_companys_news_is_digested_not_pushed(ticker: str, headline: str) -> None:
    out = await judged(ticker, headline)
    assert out is not None
    story, v = out
    assert story.flags == ["about_other"]
    assert not v.critical and not v.heavy and v.n >= DIGEST_FROM
