"""Should-merge / should-not-merge headline pairs from research 04 section 11.2
(BUILD_PLAN P5) [O-17, O-19, O-22]."""

from __future__ import annotations

from datetime import timedelta

import pytest

from newsengine.clock import FakeClock
from newsengine.cluster import Clusterer, FixtureEmbedder, HashingEmbedder
from newsengine.cluster.embedder import Embedder
from newsengine.config import ClusteringSettings
from newsengine.models import Article
from newsengine.store.memory import InMemoryStore
from tests.conftest import EMBEDDING_FIXTURE
from tests.unit.cluster.helpers import T0, make_article
from tests.unit.cluster.merge_cases import SHOULD_MERGE, SHOULD_NOT_MERGE, Pair

ALIASES = {
    "NVDA": ["Nvidia"],
    "AAPL": ["Apple"],
    "MSFT": ["Microsoft"],
    "GOOGL": ["Alphabet", "Google", "GOOG"],
    "AMZN": ["Amazon"],
}


async def run_pair(
    pair: Pair, embedder: Embedder, gap: timedelta = timedelta(minutes=10)
) -> tuple[Clusterer, Article, Article]:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), embedder, ClusteringSettings(), clock, aliases=ALIASES)
    a = make_article(pair.a, pair.tickers, T0, outlet="reuters")
    b_tickers = ("NVDA",) if pair.path == "roundup" else pair.tickers
    b = make_article(pair.b, b_tickers, T0 + gap, outlet="cnbc")
    await cl.ingest([a])
    clock.advance(gap.total_seconds())
    await cl.ingest([b])
    return cl, a, b


def story_of(cl: Clusterer, article_id: str, ticker: str) -> str | None:
    for s in cl.stories(ticker):
        if article_id in s.article_ids:
            return s.id
    return None


LEXICAL = [p for p in SHOULD_MERGE if p.path != "3b"]
SEMANTIC = [p for p in SHOULD_MERGE if p.path == "3b"]


@pytest.mark.parametrize("pair", LEXICAL, ids=lambda p: f"merge{p.no}")
async def test_should_merge_lexical_and_type_rule(pair: Pair) -> None:
    cl, a, b = await run_pair(pair, HashingEmbedder())
    for ticker in pair.tickers:
        sa, sb = story_of(cl, a.id, ticker), story_of(cl, b.id, ticker)
        assert sa is not None and sa == sb, f"case {pair.no} split on {ticker}"
        assert len(cl.stories(ticker)) == 1
    stored = {s.id: s for s in cl.stories()}
    if pair.path == "layer2":
        b_stored = await cl.store.find_exact(None, b.id, b.title_key)
        assert b_stored is not None and b_stored.syndicated_of == a.id
    if pair.no == 2:
        a_stored = await cl.store.find_exact(None, a.id, a.title_key)
        assert a_stored is not None and "update" in a_stored.flags
    if pair.no == 9:
        assert next(iter(stored.values())).corrected is True
    if pair.no == 6:
        assert next(iter(stored.values())).event_type.value == "ma_acquirer"


@pytest.mark.needs_model
@pytest.mark.parametrize("pair", SEMANTIC, ids=lambda p: f"merge{p.no}")
async def test_should_merge_semantic(pair: Pair) -> None:
    """MiniLM vectors from scripts/gen_embedding_fixtures.py (skipped until they exist)."""
    if not EMBEDDING_FIXTURE.exists():
        pytest.skip("embedding fixture not generated yet")
    cl, a, b = await run_pair(pair, FixtureEmbedder(EMBEDDING_FIXTURE))
    ticker = pair.tickers[0]
    assert story_of(cl, a.id, ticker) == story_of(cl, b.id, ticker) is not None


async def test_semantic_cases_stay_split_in_lexical_mode() -> None:
    """Without a model, paraphrases split rather than false-merge (research 04 s5.2)."""
    for pair in SEMANTIC:
        cl, a, b = await run_pair(pair, HashingEmbedder())
        ticker = pair.tickers[0]
        assert story_of(cl, a.id, ticker) != story_of(cl, b.id, ticker)


@pytest.mark.parametrize("pair", SHOULD_NOT_MERGE, ids=lambda p: f"split{p.no}")
async def test_should_not_merge(pair: Pair) -> None:
    gap = timedelta(days=4) if pair.no == 9 else timedelta(minutes=10)
    cl, a, b = await run_pair(pair, HashingEmbedder(), gap)
    if pair.path == "roundup":
        assert cl.stories("MSFT") == []
        nvda = cl.stories("NVDA")
        assert len(nvda) == 1 and nvda[0].article_ids == [b.id]
        assert a.id in cl.roundup_bucket(T0.date())
        return
    ticker = pair.tickers[0]
    sa, sb = story_of(cl, a.id, ticker), story_of(cl, b.id, ticker)
    assert sa is not None and sb is not None and sa != sb, f"case {pair.no} merged"


async def test_multi_ticker_article_lands_in_each_ticker() -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock)
    art = make_article("Microsoft signs $10 billion Nvidia chip deal", ("MSFT", "NVDA"))
    updates = await cl.ingest([art])
    assert sorted(u.story.ticker for u in updates) == ["MSFT", "NVDA"]
    assert all(u.is_new and u.added_article_ids == (art.id,) for u in updates)
    nvda, msft = cl.stories("NVDA"), cl.stories("MSFT")
    assert len(nvda) == 1 and len(msft) == 1 and nvda[0].id != msft[0].id
    stored = await cl.store.find_exact(None, art.id, art.title_key)
    assert stored is not None
    assert stored.story_ids == {"MSFT": msft[0].id, "NVDA": nvda[0].id}
