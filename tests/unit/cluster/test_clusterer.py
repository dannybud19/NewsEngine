"""Clusterer windows, anti-chaining, roundups, stats, store.similar, determinism, corrections
(BUILD_PLAN P5) [O-17, O-22, O-23, research 04 s6, s7, s10]."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from datetime import datetime, timedelta

import numpy as np
import pytest
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.cluster import Clusterer, FixtureEmbedder, HashingEmbedder, StoryUpdate
from newsengine.cluster.clusterer import LATE_COPY_FIELD, NEEDS_REVIEW_FLAG
from newsengine.cluster.embedder import Embedder
from newsengine.config import DEFAULT_TICKERS, ClusteringSettings, EmbedderThresholds
from newsengine.digest.pairs import pair_items
from newsengine.models import Article, Corroboration, DigestItem, StoryStatus
from newsengine.news.outlets import count_outlets
from newsengine.store.memory import InMemoryStore
from newsengine.taxonomy import EventType, SourceKind
from tests.fakes.market import engine_settings
from tests.unit.cluster.helpers import T0, make_article

H = timedelta(hours=1)
M = timedelta(minutes=1)

EARNINGS = [
    "Nvidia beats estimates as data center revenue jumps 94%",
    "NVIDIA Q3 earnings top Wall Street forecasts on AI chip demand",
    "Nvidia quarterly results beat consensus",
    "Nvidia EPS beats estimates",
    "Nvidia reports record quarterly revenue",
]


def make(
    embedder: Embedder | None = None,
    cfg: ClusteringSettings | None = None,
    store: InMemoryStore | None = None,
) -> tuple[Clusterer, FakeClock]:
    clock = FakeClock(T0)
    cl = Clusterer(
        store or InMemoryStore(), embedder or HashingEmbedder(), cfg or ClusteringSettings(), clock
    )
    return cl, clock


async def feed(cl: Clusterer, clock: FakeClock, *arts: Article) -> list[StoryUpdate]:
    latest = max(a.published_at for a in arts)
    if clock.now() < latest:
        clock.advance((latest - clock.now()).total_seconds())
    return await cl.ingest(list(arts))


def rendered(cl: Clusterer, ticker: str = "NVDA") -> list[DigestItem]:
    items = [
        DigestItem(
            ticker=ticker,
            story_id=s.id,
            headline=s.headline,
            one_line=s.headline,
            event_type=s.event_type,
            url=s.sources[0].url,
        )
        for s in cl.stories(ticker)
    ]
    rows = pair_items(items, engine_settings(), cl.article_for_url)
    assert sorted(url for row in rows for url in row.model_dump().get("urls", [row.url])) == sorted(
        item.url for item in items
    )
    return rows


def check_deal_roles(cl: Clusterer, target: str, priced: bool) -> None:
    for ticker, role in (("MSFT", EventType.MA_ACQUIRER), (target, EventType.TAKEOVER_TARGET)):
        stories = cl.stories(ticker)
        assert len(stories) == 2 and all(
            len(s.article_ids) == 1 and s.event_type is role for s in stories
        )
        rows = rendered(cl, ticker)
        assert len(rows) == (1 if priced else 2)
        assert all(row.event_type is role for row in rows)


def members(cl: Clusterer, ticker: str = "NVDA") -> list[list[str]]:
    return [s.article_ids for s in cl.stories(ticker)]


async def test_window_25h_new_story() -> None:
    cl, clock = make()
    a = make_article(EARNINGS[0], at=T0)
    b = make_article(EARNINGS[1], at=T0 + 25 * H, outlet="cnbc")
    await feed(cl, clock, a)
    (up,) = await feed(cl, clock, b)
    assert up.is_new
    assert members(cl) == [[a.id], [b.id]]
    # it would have matched (same singleton type), so it is linked to the old story
    assert up.story.follows == cl.stories()[0].id
    # control: 23 h later it joins
    cl2, clock2 = make()
    await feed(cl2, clock2, a)
    await feed(cl2, clock2, make_article(EARNINGS[1], at=T0 + 23 * H, outlet="cnbc"))
    assert len(cl2.stories()) == 1


async def test_lifespan_80h_new_story_with_follows() -> None:
    cl, clock = make()
    arts = [
        make_article(EARNINGS[i], at=T0 + 20 * i * H, outlet=o)
        for i, o in enumerate(["reuters", "cnbc", "ap", "wsj", "bloomberg"])
    ]
    for art in arts[:4]:
        await feed(cl, clock, art)
    assert members(cl) == [[a.id for a in arts[:4]]]  # idle never exceeded 24 h
    (up,) = await feed(cl, clock, arts[4])  # 80 h after first_seen: past the 72 h lifespan
    assert up.is_new
    first = cl.stories()[0]
    assert up.story.follows == first.id
    assert up.story.article_ids == [arts[4].id]


def _unit(deg: float) -> list[float]:
    r = math.radians(deg)
    return [math.cos(r), math.sin(r), 0.0]


async def test_anti_chaining() -> None:
    texts = {
        "Nvidia alpha one": 0.0,
        "Nvidia gamma two": 5.0,
        "Nvidia delta three": -5.0,
        "Nvidia beta four": 36.0,  # B: ~ A members (cos 0.81 .. 0.86)
        "Nvidia omega five": 72.0,  # C: ~ B (cos 0.81) but far from the story centroid
    }
    emb = FixtureEmbedder.from_texts({t.lower(): _unit(d) for t, d in texts.items()})
    cfg = ClusteringSettings(thresholds={"fixture": EmbedderThresholds(t_high=0.80, t_low=0.62)})
    cl, clock = make(emb, cfg)
    arts = [make_article(t, at=T0 + i * M, outlet="reuters") for i, t in enumerate(texts)]
    for art in arts[:4]:
        await feed(cl, clock, art)
    assert members(cl) == [[a.id for a in arts[:4]]]  # A, A2, A3 and B chained in fine
    story = cl.stories()[0]
    c = np.asarray(_unit(72.0))
    assert float(c @ np.asarray(_unit(36.0))) >= 0.80  # C ~ B above t_high
    assert float(c @ np.asarray(story.centroid)) < 0.62 - 0.10  # but not ~ the centroid
    (up,) = await feed(cl, clock, arts[4])
    assert up.is_new and up.story.article_ids == [arts[4].id]


async def test_roundup_bucket_never_seeds() -> None:
    cl, clock = make()
    roundup = make_article(
        "Nvidia, Apple and Amazon lead the Magnificent Seven higher", ("AAPL", "AMZN", "NVDA")
    )
    flagged = make_article("Stocks to watch: Nvidia, Microsoft", ("MSFT", "NVDA"), T0 + M)
    assert await feed(cl, clock, roundup, flagged) == []
    assert cl.stories() == []
    assert cl.roundup_bucket(T0.date()) == [roundup.id, flagged.id]
    stored = await cl.store.find_exact(None, roundup.id, roundup.title_key)
    assert stored is not None and "roundup" in stored.flags and not stored.story_ids
    # a later single-company story never absorbs a roundup, and a roundup never joins one
    single = make_article(EARNINGS[0], at=T0 + 2 * M)
    (up,) = await feed(cl, clock, single)
    assert up.is_new and up.story.article_ids == [single.id]
    again = make_article("Magnificent Seven: Nvidia beats estimates", ("NVDA",), T0 + 3 * M)
    assert await feed(cl, clock, again) == []
    assert members(cl) == [[single.id]]


async def test_story_stats_use_count_outlets() -> None:
    cl, clock = make()
    arts = [
        make_article(EARNINGS[0], at=T0, outlet="reuters"),
        make_article(
            "Nvidia quarterly results beat consensus",
            at=T0 + M,
            outlet="businesswire",
            source_kind=SourceKind.WIRE,
        ),
        make_article(EARNINGS[1], at=T0 + 5 * M, outlet="cnbc"),
        make_article(EARNINGS[3], at=T0 + 10 * M, outlet="marketwatch"),
        make_article(EARNINGS[4], at=T0 + 45 * M, outlet="fool"),  # after the 30 min window
    ]
    for art in arts:
        await feed(cl, clock, art)
    (story,) = cl.stories()
    assert story.article_ids == [a.id for a in arts]
    stored = [await cl.store.find_exact(None, a.id, a.title_key) for a in arts]
    count = count_outlets([s for s in stored if s is not None], T0)
    assert story.weighted_outlets_30m == count.weighted == 2.6
    assert story.tier1_outlets_30m == count.tier1_in_window == 2
    assert story.has_primary_source is count.has_primary_source is True
    assert story.outlets == sorted(count.outlets) == ["cnbc", "fool", "marketwatch", "reuters"]
    assert story.corroboration is Corroboration.CONFIRMED
    # headline prefers a primary or tier-1 source, earliest first
    assert story.headline_article_id == arts[0].id
    persisted = await cl.store.get_story(story.id)
    assert persisted is not None and persisted.weighted_outlets_30m == 2.6


class SpyStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.similar_calls: list[tuple[str, int, datetime, int]] = []

    async def similar(
        self, ticker: str, vector: Sequence[float], since: datetime, k: int = 10
    ) -> list[tuple[Article, float]]:
        self.similar_calls.append((ticker, len(vector), since, k))
        return await super().similar(ticker, vector, since, k)


async def test_uses_store_similar_on_semantic_path() -> None:
    texts = ["nvidia alpha one", "nvidia beta two"]
    emb = FixtureEmbedder.from_texts({texts[0]: [1.0, 0.0], texts[1]: [0.9, 0.1]})
    spy = SpyStore()
    cl, clock = make(emb, store=spy)
    a = make_article("Nvidia alpha one", at=T0)
    b = make_article("Nvidia beta two", at=T0 + 10 * M, outlet="cnbc")
    await feed(cl, clock, a)
    await feed(cl, clock, b)
    now = clock.now()
    assert ("NVDA", 2, now - 72 * H, 10) in spy.similar_calls
    assert members(cl) == [[a.id, b.id]]  # cos 0.99 >= t_high
    stored = await spy.find_exact(None, b.id, b.title_key)
    assert stored is not None and stored.embedding is not None and stored.embedder == "fixture"
    # lexical mode never calls similar() [O-22]
    lex_spy = SpyStore()
    cl2, clock2 = make(HashingEmbedder(), store=lex_spy)
    await feed(cl2, clock2, a)
    await feed(cl2, clock2, b)
    assert lex_spy.similar_calls == []


async def test_semantic_mid_band_needs_corroboration() -> None:
    texts = {
        "Apple to pay $490 million in China suit": [1.0, 0.0],
        "Apple agrees to $490M payout": [0.7, math.sqrt(1 - 0.49)],  # cos 0.70: mid band
        "Apple sees strong demand for new phone": [0.7, -math.sqrt(1 - 0.49)],
    }
    emb = FixtureEmbedder.from_texts({k.lower(): v for k, v in texts.items()}, name="minilm")
    cl, clock = make(emb)
    keys = list(texts)
    a = make_article(keys[0], "AAPL", T0)
    b = make_article(keys[1], "AAPL", T0 + M, outlet="cnbc")  # money matches: corroborated
    c = make_article(keys[2], "AAPL", T0 + 2 * M, outlet="ap")  # nothing shared
    for art in (a, b, c):
        await feed(cl, clock, art)
    assert members(cl, "AAPL") == [[a.id, b.id], [c.id]]


async def test_deterministic_order() -> None:
    base = [
        make_article(EARNINGS[0], at=T0, outlet="reuters"),
        make_article(EARNINGS[0] + " (Reuters)", at=T0 + M, outlet="yahoo"),
        make_article(EARNINGS[1], at=T0 + 2 * M, outlet="cnbc"),
        make_article("Nvidia CFO Colette Kress to retire", at=T0 + 3 * M, outlet="ap"),
        make_article("Microsoft signs $10 billion Nvidia chip deal", ("MSFT", "NVDA"), T0 + 4 * M),
        make_article("Amazon in talks to buy Peloton", "AMZN", T0 + 5 * M),
        make_article("Amazon in talks to buy iRobot", "AMZN", T0 + 6 * M, outlet="cnbc"),
        make_article("Amazon is in talks to buy Peloton, sources say", "AMZN", T0 + 7 * M),
        make_article("Nvidia stock rises 3% in premarket trading", at=T0 + 8 * M),
    ]
    results = []
    for seed in (None, 1, 2, 3):
        batch = list(base)
        if seed is not None:
            random.Random(seed).shuffle(batch)
        cl, clock = make()
        clock.advance(3600)
        await cl.ingest(batch)
        results.append(
            (
                [(s.id, s.ticker, s.article_ids, s.headline_article_id) for s in cl.stories()],
                {
                    a.id: (await cl.store.find_exact(None, a.id, a.title_key)).story_ids  # type: ignore[union-attr]
                    for a in base
                },
            )
        )
    assert all(r == results[0] for r in results[1:])
    # NVDA: earnings (3 articles), CFO exit, deal, price move; MSFT: deal; AMZN: Peloton (2), iRobot
    assert len(results[0][0]) == 7


async def test_correction_marks_story_corrected() -> None:
    cl, clock = make()
    plain = make_article("Nvidia to invest $5 billion in Intel", at=T0)
    fixed = make_article(
        "CORRECTED-Nvidia to invest $5 billion in Intel", at=T0 + 30 * M, outlet="cnbc"
    )
    (first,) = await feed(cl, clock, plain)
    assert first.story.corrected is False
    (up,) = await feed(cl, clock, fixed)
    assert not up.is_new and up.added_article_ids == (fixed.id,)
    assert up.story.corrected is True
    assert "corrected" in up.changed_fields
    stored = await cl.store.get_story(up.story.id)
    assert stored is not None and stored.corrected is True


async def test_reseen_article_keeps_story_and_flags_review() -> None:
    cl, clock = make()
    a = make_article(EARNINGS[0], at=T0)
    b = make_article(EARNINGS[1], at=T0 + M, outlet="cnbc")
    await feed(cl, clock, a, b)
    sid = cl.stories()[0].id
    # same URL, a new version that is now a different kind of story (type guard fires)
    edited = b.model_copy(
        update={
            "title": "CORRECTED-Nvidia CFO Colette Kress to resign",
            "title_norm": "nvidia cfo colette kress to resign",
            "flags": ["correction"],
            "content_hash": "changed",
        }
    )
    with capture_logs() as logs:
        (up,) = await feed(cl, clock, edited)
    assert up.story.id == sid and up.added_article_ids == ()
    assert up.story.corrected is True
    stored = await cl.store.find_exact(None, b.id, b.title_key)
    assert stored is not None and NEEDS_REVIEW_FLAG in stored.flags
    assert stored.story_ids == {"NVDA": sid}
    assert any(e["event"] == "cluster.needs_review" for e in logs)
    # an unchanged re-poll touches nothing
    assert await feed(cl, clock, a) == []


async def test_sweep_closes_and_late_copy_attaches() -> None:
    cl, clock = make()
    a = make_article(EARNINGS[0], at=T0)
    await feed(cl, clock, a)
    clock.advance(26 * 3600)
    closed = await cl.sweep(clock.now())
    assert [s.status for s in closed] == [StoryStatus.CLOSED]
    assert (await cl.store.get_story(closed[0].id)).status is StoryStatus.CLOSED  # type: ignore[union-attr]
    # a copy published 2 h after the original but only seen a day later
    late = make_article(
        EARNINGS[0] + " (Reuters)", at=T0 + 2 * H, outlet="yahoo", seen_after=24 * H
    )
    (up,) = await cl.ingest([late])
    assert not up.is_new and LATE_COPY_FIELD in up.changed_fields
    assert up.story.status is StoryStatus.CLOSED and up.story.article_ids == [a.id, late.id]
    assert up.story.last_seen == T0  # a late copy never extends the story
    # long after, the story is evicted from memory (it stays in the store)
    clock.advance(8 * 24 * 3600)
    await cl.sweep(clock.now())
    assert cl.stories() == []
    assert await cl.store.get_story(closed[0].id) is not None


async def test_load_active_after_restart() -> None:
    store = InMemoryStore()
    cl, clock = make(store=store)
    a = make_article(EARNINGS[0], at=T0)
    await feed(cl, clock, a)
    cl2, clock2 = make(store=store)
    assert await cl2.load_active(clock2.now()) == 1
    b = make_article(EARNINGS[1], at=T0 + 10 * M, outlet="cnbc")
    (up,) = await feed(cl2, clock2, b)
    assert not up.is_new and up.story.article_ids == [a.id, b.id]
    assert await cl2.load_active(clock2.now()) == 1  # idempotent


@pytest.mark.parametrize("reverse", [False, True])
async def test_relaxed_members_survive_reload_and_restore_ordinary_matches(reverse):
    store = InMemoryStore()
    cl, clock = make(store=store)
    prefix = "Nvidia Q3 earnings: "
    revenue = make_article(prefix + "revenue $35 billion", at=T0)
    eps = make_article(prefix + "EPS $0.81", at=T0, outlet="local")
    for item in [eps, revenue] if reverse else [revenue, eps]:
        await feed(cl, clock, item)
    restored, clock = make(store=store)
    assert await restored.load_active(clock.now()) == 2
    assert len(rendered(restored)) == 1
    later = make_article(prefix + "EPS $0.62, revenue $35 billion", at=T0 + M, outlet="bloomberg")
    await feed(restored, clock, later)
    again, clock = make(store=store)
    assert await again.load_active(clock.now()) == 2
    by_id = {s.id: s.article_ids for s in again.stories()}
    assert sorted(by_id.values()) == sorted([[revenue.id, later.id], [eps.id]])
    articles = await store.recent_articles("NVDA", T0)
    assert len(articles) == 3
    assert all(a.id in by_id[a.story_ids["NVDA"]] for a in articles)


async def test_relaxed_earnings_enrichment_checks_every_member():
    cl, clock = make()
    prefix = "Nvidia Q3 earnings: "
    revenue = make_article(prefix + "revenue $35 billion", at=T0)
    eps = make_article(prefix + "EPS $0.81", at=T0 + M, outlet="local")
    updates = await feed(cl, clock, revenue, eps)
    assert len(updates) == 2 and len(rendered(cl)) == 1
    [merged] = [u for u in updates if u.story.headline == revenue.title]
    later = make_article(prefix + "EPS $0.62, revenue $35 billion", at=T0, outlet="bloomberg")
    await cl.attach(merged.story.id, [later])
    assert sorted(s.article_ids for s in cl.stories()) == sorted([[revenue.id, later.id], [eps.id]])


@pytest.mark.parametrize("layer", ["copy", "semantic"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_generic_rewrite_finds_ordinary_story_after_optional_merge(layer, reverse):
    original = "Nvidia Q3 earnings: revenue $35 billion"
    other = "Nvidia Q3 earnings: EPS $0.81"
    rewrite = "Nvidia brought in $35 billion"
    store = InMemoryStore()
    snippet = " ".join(f"n{i}" for i in range(90)) if layer == "copy" else None
    emb = (
        FixtureEmbedder.from_texts(
            {original.lower(): [1.0, 0.0], other.lower(): [0.0, 1.0], rewrite.lower(): [1.0, 0.0]}
        )
        if layer == "semantic"
        else HashingEmbedder()
    )
    cl, clock = make(emb, store=store)
    first = make_article(original, at=T0, snippet=snippet)
    eps = make_article(other, at=T0, outlet="local")
    for article in [eps, first] if reverse else [first, eps]:
        await feed(cl, clock, article)
    assert len(cl.stories()) == 2 and len(rendered(cl)) == 1
    later = make_article(rewrite, at=T0 + M, outlet="bloomberg", snippet=snippet)
    await feed(cl, clock, later)
    assert sorted(s.article_ids for s in cl.stories()) == sorted([[first.id, later.id], [eps.id]])
    stored = await store.find_exact(None, later.id, later.title_key)
    assert stored and stored.syndicated_of == (first.id if layer == "copy" else None)


@pytest.mark.parametrize("detached", [True, False])
async def test_late_copy_preserves_closure_after_optional_merge(detached: bool) -> None:
    cl, clock = make()
    snippet = " ".join(f"n{i}" for i in range(90))
    revenue = make_article("Nvidia Q3 earnings: revenue $35 billion", at=T0, snippet=snippet)
    eps = make_article("Nvidia Q3 earnings: EPS $0.81", at=T0, outlet="local")
    for article in [eps, revenue] if detached else [revenue, eps]:
        await feed(cl, clock, article)
    clock.advance(25 * 3600)
    closed = await cl.sweep(clock.now())
    assert len(closed) == 2 and all(s.status is StoryStatus.CLOSED for s in closed)
    copy = make_article(
        "Nvidia brought in $35 billion", at=T0 + 23 * H, outlet="bloomberg", snippet=snippet
    )
    updates = await feed(cl, clock, copy)
    assert sorted(members(cl)) == sorted([[revenue.id, copy.id], [eps.id]])
    for update in updates:
        stored = await cl.store.get_story(update.story.id)
        assert stored and stored.status is StoryStatus.CLOSED
        assert stored.first_seen == stored.last_seen == T0
        if copy.id in stored.article_ids:
            assert LATE_COPY_FIELD in update.changed_fields


async def test_load_active_restores_vectors() -> None:
    emb = FixtureEmbedder.from_texts(
        {"nvidia alpha one": [1.0, 0.0], "nvidia beta two": [0.95, 0.05]}
    )
    store = InMemoryStore()
    cl, clock = make(emb, store=store)
    await feed(cl, clock, make_article("Nvidia alpha one", at=T0))
    cl2, clock2 = make(emb, store=store)
    await cl2.load_active(clock2.now())
    (up,) = await feed(cl2, clock2, make_article("Nvidia beta two", at=T0 + M, outlet="cnbc"))
    assert not up.is_new


class BrokenEmbedder:
    name = "minilm"
    dim = 384
    semantic = True

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        raise OSError("model weights unreachable")


async def test_embedder_failure_degrades_to_lexical() -> None:
    cl, clock = make(BrokenEmbedder())
    with capture_logs() as logs:
        (up,) = await feed(cl, clock, make_article(EARNINGS[0]))
    assert up.is_new
    assert cl.embedder.semantic is False
    assert any(e["event"] == "cluster.embedder_failed" for e in logs)


async def test_classifies_and_upgrades_generic_story_type() -> None:
    cl, clock = make()
    a = make_article("Amazon reportedly in talks to buy Peloton", "AMZN")
    (up,) = await feed(cl, clock, a)
    assert up.story.event_type is EventType.MA_ACQUIRER
    stored = await cl.store.find_exact(None, a.id, a.title_key)
    assert stored is not None and "rumour" in stored.flags
    assert stored.type_confidence is not None and abs(stored.type_confidence - 0.595) < 1e-9
    # a filing keeps its 8-K type at primary confidence
    filing = make_article(
        "8-K Item 2.02 results of operations",
        "AMZN",
        T0 + M,
        outlet="sec",
        source_kind=SourceKind.FILING,
        event_type="earnings",
    )
    (fu,) = await feed(cl, clock, filing)
    assert fu.story.event_type is EventType.EARNINGS and fu.story.has_primary_source


ALIASES = {"MSFT": ["Microsoft"], "NVDA": ["Nvidia"], "AAPL": ["Apple"]}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "ticker,first,second,same",
    [
        (
            "MSFT",
            "Microsoft To Buy TikTok Rival Backed By SoftBank",
            "Microsoft To Buy Slack Rival Backed By Sequoia",
            False,
        ),
        (
            "MSFT",
            "Microsoft to acquire AI startup Perplexity",
            "AI startup Anthropic agrees to be acquired by Microsoft",
            False,
        ),
        (
            "MSFT",
            "Microsoft to acquire AI startup Perplexity",
            "Perplexity agrees to be acquired by Microsoft",
            False,
        ),
        (
            "MSFT",
            "Microsoft to buy TikTok",
            "TikTok rival, Triller, to be acquired by Microsoft",
            False,
        ),
        (
            "MSFT",
            "Microsoft to buy Triller",
            "TikTok rival, Triller, to be acquired by Microsoft",
            False,
        ),
        (
            "MSFT",
            "Microsoft to acquire Sony rival, Nintendo",
            "Nintendo to be bought by Microsoft",
            False,
        ),
        (
            "MSFT",
            "Microsoft to buy Call of Duty maker Activision",
            "Video game maker Activision to be bought by MSFT",
            False,
        ),
        ("NVDA", "Nvidia buys Run:ai", "Run:ai to be acquired by NVDA", True),
        ("MSFT", "Microsoft buys Slack", "Microsoft to buy a rival of Slack", False),
        ("MSFT", "Microsoft buys AMD", "Microsoft to acquire AMD from Nvidia", True),
        (
            "MSFT",
            "Microsoft buys Activision, the latest game studio to be acquired",
            "Activision agrees to be acquired by MSFT",
            False,
        ),
        ("MSFT", "Microsoft buys AMD", "Microsoft to acquire AMD from rival Nvidia", True),
        ("MSFT", "Microsoft buys AMD", "Microsoft to acquire Intel from AMD", False),
        (
            "MSFT",
            "Microsoft to buy TikTok rival, backed by SoftBank",
            "Microsoft buys SoftBank",
            False,
        ),
        ("MSFT", "Microsoft buys AMD", "Nvidia rival AMD agrees to be bought by Microsoft", False),
        (
            "MSFT",
            "Microsoft to buy Uber rival Via for as much as $2 billion",
            "Via to be acquired by Microsoft",
            False,
        ),
        (
            "GOOGL",
            "Alphabet to buy Via",
            "Alphabet to acquire Uber rival Via in a definitive agreement",
            False,
        ),
        (
            "GOOGL",
            "Alphabet to buy Via",
            "Alphabet to acquire Uber rival Via for as much as $2 billion",
            False,
        ),
        (
            "GOOGL",
            "Google buys Uber competitor, Via, for roughly $3 billion",
            "Alphabet to buy Via",
            False,
        ),
        ("GOOGL", "Google buys Uber rival via debt financing", "Alphabet to buy Via", False),
        (
            "AMZN",
            "Amazon buys ASOS competitor, ABOUT YOU",
            "ABOUT YOU to be bought by Amazon",
            False,
        ),
        ("AMZN", "Amazon to buy Next for $15 a share", "Next to be acquired by AMZN", False),
        (
            "AMZN",
            "Amazon to buy Next for $15 a share",
            "Next to be acquired by AMZN for $15 a share",
            True,
        ),
        ("AMZN", "Amazon to acquire One Medical", "One Equity to be acquired by Amazon", False),
        (
            "AMZN",
            "AI startup One Medical to be acquired by Amazon",
            "AI startup One Equity to be acquired by Amazon",
            True,
        ),
        ("AAPL", "Apple to buy tech startup Orbit", "Orbit to be acquired by AAPL", False),
        ("MSFT", "Microsoft buys music startup", "Microsoft buys payments startup", False),
    ],
)
async def test_deal_party_spans(ticker, first, second, same, reverse) -> None:
    clock = FakeClock(T0)
    aliases = {t.symbol: [t.company, *t.aliases] for t in DEFAULT_TICKERS}
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=aliases)
    titles = (second, first) if reverse else (first, second)
    for i, title in enumerate(titles):
        (update,) = await feed(cl, clock, make_article(title, ticker, T0 + i * M))
        # Main assigns the passive role on a second predicate in the same title.
        expected = (
            EventType.TAKEOVER_TARGET if title.endswith("to be acquired") else EventType.MA_ACQUIRER
        )
        assert update.story.event_type is expected
    assert len(rendered(cl, ticker)) == (1 if same else 2)


@pytest.mark.parametrize("reverse", [False, True])
async def test_similarity_retains_main_classification_and_confirmation(reverse: bool) -> None:
    titles = ["Microsoft to buy Nvidia", "Microsoft to buy Nvidia rival AMD"]
    if reverse:
        titles.reverse()
    emb = FixtureEmbedder.from_texts({title.lower(): [1.0, 0.0] for title in titles})
    cl, clock = make(emb)
    for i, title in enumerate(titles):
        await feed(cl, clock, make_article(title, "NVDA", T0 + i * M, outlet=("reuters", "wsj")[i]))
    [story] = cl.stories("NVDA")
    assert story.event_type is EventType.MA_ACQUIRER
    assert story.corroboration is Corroboration.CONFIRMED
    assert story.headline == titles[0]
    await cl.attach(
        story.id,
        [
            make_article(
                "Microsoft to acquire AMD backed by Nvidia", "NVDA", T0 + 2 * M, outlet="bloomberg"
            )
        ],
    )
    assert cl.stories("NVDA")[0].corroboration is Corroboration.CONFIRMED


async def test_deal_type_is_per_ticker() -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    art = make_article("Microsoft to acquire Nvidia for $500 billion", ("MSFT", "NVDA"))
    await feed(cl, clock, art)
    assert cl.stories("MSFT")[0].event_type is EventType.MA_ACQUIRER
    assert cl.stories("NVDA")[0].event_type is EventType.TAKEOVER_TARGET
    passive = make_article("Activision agrees to be acquired by Microsoft", "MSFT", T0 + M)
    (up,) = await feed(cl, clock, passive)
    assert up.story.event_type is EventType.MA_ACQUIRER  # never a critical target for MSFT


async def test_window_is_two_sided() -> None:
    cl, clock = make()
    a = make_article("Nvidia CFO Colette Kress to resign", at=T0)
    clock.advance(3600)
    await cl.ingest([a])
    old = make_article("Nvidia CFO Colette Kress steps down", at=T0 - 60 * H, outlet="cnbc")
    (up,) = await cl.ingest([old])
    assert up.is_new  # published 60 h before the story: not the same story
    assert cl.stories()[1].first_seen == T0
    # 10 h earlier is inside the window: it joins and first_seen moves back
    near = make_article("Nvidia CFO Colette Kress quits", at=T0 - 10 * H, outlet="ap")
    (up2,) = await cl.ingest([near])
    assert not up2.is_new and up2.story.first_seen == T0 - 10 * H


async def test_exec_exits_merge_only_for_same_role() -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    ceo = make_article("Apple CEO Tim Cook to step down", "AAPL", T0)
    cfo = make_article("Apple CFO Luca Maestri resigns", "AAPL", T0 + 2 * H, outlet="cnbc")
    ceo2 = make_article("Tim Cook stepping down as Apple chief executive", "AAPL", T0 + 3 * H)
    for art in (ceo, cfo, ceo2):
        await feed(cl, clock, art)
    assert members(cl, "AAPL") == [[ceo.id, ceo2.id], [cfo.id]]


async def test_same_headline_a_day_later_is_not_a_late_copy() -> None:
    cl, clock = make()
    day1 = make_article("Nvidia stock rises 3% in premarket trading", at=T0)
    await feed(cl, clock, day1)
    for i, hours in enumerate((30, 70)):
        again = make_article(
            "Nvidia stock rises 3% in premarket trading", at=T0 + hours * H, outlet=f"o{i}"
        )
        (up,) = await feed(cl, clock, again)
        assert up.is_new
    assert cl.stories()[0].article_ids == [day1.id]
    assert cl.stories()[0].last_seen == T0


async def test_guidance_raise_and_cut_do_not_merge() -> None:
    cl, clock = make()
    up = make_article("Microsoft raises full-year guidance", "MSFT", T0)
    down = make_article("Microsoft cuts full-year guidance", "MSFT", T0 + H, outlet="cnbc")
    same = make_article("Microsoft lifts its annual outlook", "MSFT", T0 + 2 * H, outlet="ap")
    for art in (up, down, same):
        await feed(cl, clock, art)
    assert members(cl, "MSFT") == [[up.id, same.id], [down.id]]


# ------------------------------------------------------------ O-64(c): active vs passive deals
ACTIVE = "Microsoft to acquire Activision for $69 billion"
PASSIVE = "Activision agrees to be acquired by Microsoft"


@pytest.mark.parametrize("order", [(ACTIVE, PASSIVE), (PASSIVE, ACTIVE)], ids=["active", "passive"])
@pytest.mark.parametrize("priced", [False, True])
async def test_active_and_passive_deal_headlines_merge(order: tuple[str, str], priced) -> None:
    if priced:
        order = tuple(title + " for $69 billion" if title == PASSIVE else title for title in order)
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    await feed(cl, clock, make_article(order[0], "MSFT"))
    (up,) = await feed(cl, clock, make_article(order[1], "MSFT", T0 + M, outlet="cnbc"))
    assert up.is_new and len(cl.stories("MSFT")) == 2
    rows = rendered(cl, "MSFT")
    assert len(rows) == (1 if priced else 2)
    assert all(row.event_type is EventType.MA_ACQUIRER for row in rows)


@pytest.mark.parametrize("priced", [False, True])
async def test_active_and_passive_merge_keeps_per_ticker_roles(priced) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    active = make_article("Microsoft to acquire Nvidia for $500 billion", ("MSFT", "NVDA"))
    passive = make_article(
        "Nvidia agrees to be acquired by Microsoft" + (" for $500 billion" if priced else ""),
        ("MSFT", "NVDA"),
        T0 + M,
        outlet="cnbc",
    )
    await feed(cl, clock, active)
    ups = await feed(cl, clock, passive)
    assert [u.is_new for u in ups] == [True, True]
    check_deal_roles(cl, "NVDA", priced)


async def test_opposite_voice_cannot_extend_an_already_conflicting_story():
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    seed = "Microsoft to acquire Nvidia"
    for i, title in enumerate((seed, seed + " for $40 billion", seed + " for $70 billion")):
        await feed(cl, clock, make_article(title, at=T0 + i * M))
    [ordinary] = cl.stories()
    assert len(ordinary.article_ids) == 3
    passive = make_article("Nvidia to be bought by Microsoft", at=T0 + 3 * M, outlet="bloomberg")
    [update] = await feed(cl, clock, passive)
    assert update.is_new


async def test_passive_headline_for_another_target_stays_split() -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    await feed(cl, clock, make_article(ACTIVE, "MSFT"))
    (up,) = await feed(
        cl, clock, make_article("Zynga agrees to be acquired by Microsoft", "MSFT", T0 + M)
    )
    assert up.is_new and len(cl.stories("MSFT")) == 2


@pytest.mark.parametrize(
    "headline",
    [
        "Uber Rival Via Agrees to Be Acquired by Alphabet",
        "Uber rival Via plans to be acquired by Alphabet",
        "Uber rival Via expected to be acquired by Alphabet",
        "Uber rival Via in talks to be acquired by Alphabet",
        "Uber rival Via Transportation to be acquired by Alphabet",
        "Alphabet to acquire Uber rival Via in a $2 billion deal",
        "Alphabet to acquire Uber rival Via for an undisclosed sum",
        "Alphabet to acquire Uber rival Via for more than $2 billion",
        "Alphabet to acquire Uber rival Via for 40 euros a share",
        "Alphabet to acquire Uber rival Via at 25 USD per share",
        "Alphabet to acquire Uber rival Via for an undisclosed fee",
        "Alphabet to acquire Uber rival Via with a mix of cash and stock",
        "Alphabet to acquire Uber rival Via in an undisclosed deal",
        "Alphabet to acquire Uber rival Via for cash and stock",
        "Alphabet to acquire Uber rival Via, sources say",
        "Alphabet to acquire Uber rival Via for $2 billion",
        "Alphabet to acquire Uber rival Via",
    ],
)
async def test_rival_descriptor_retains_main_split(headline: str) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=FULL_ALIASES
    )
    await feed(cl, clock, make_article("Alphabet to buy Via", "GOOGL", T0))
    (up,) = await feed(cl, clock, make_article(headline, "GOOGL", T0 + M))
    assert up.is_new and up.story.event_type is EventType.MA_ACQUIRER


@pytest.mark.parametrize(
    "method",
    [
        "As Yet Undisclosed Financing",
        "In House Funding",
        "At Market Financing",
        "In House Cash Reserves",
        "At Market Stock Sales",
    ],
)
async def test_financing_method_does_not_join_via(method: str) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=FULL_ALIASES
    )
    await feed(cl, clock, make_article("Alphabet to buy Via", "GOOGL", T0))
    title = f"Alphabet To Acquire TikTok Rival Via {method}"
    (up,) = await feed(cl, clock, make_article(title, "GOOGL", T0 + M))
    assert up.is_new and up.story.event_type is EventType.MA_ACQUIRER


async def test_rival_name_starting_with_a_preposition_retains_main_split() -> None:
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(),
        HashingEmbedder(),
        ClusteringSettings(),
        clock,
        aliases={"AMZN": ["Amazon"]},
    )
    await feed(cl, clock, make_article("Amazon to buy ABOUT YOU", "AMZN", T0))
    (up,) = await feed(
        cl, clock, make_article("Amazon to buy ASOS rival ABOUT YOU", "AMZN", T0 + M)
    )
    assert up.is_new and up.story.event_type is EventType.MA_ACQUIRER


@pytest.mark.parametrize(
    "connector",
    [
        "In",
        "For",
        "After",
        "Via",
        "After Plans For",
        "About",
        "Via Outside",
        "Via New",
        "Via Expected",
        "Via Transportation Sector",
    ],
)
async def test_unnamed_title_case_rivals_do_not_match(connector: str) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    for i, headline in enumerate(
        [
            f"Microsoft To Acquire TikTok Rival {connector} Expansion Push",
            f"Microsoft To Acquire Slack Competitor {connector} Enterprise Deal",
        ]
    ):
        (up,) = await feed(cl, clock, make_article(headline, "MSFT", T0 + i * M))
        assert up.is_new and up.story.event_type is EventType.MA_ACQUIRER


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("In Talks", "In Line"),
        ("Expected", "Expected"),
        ("Reportedly Set", "Reportedly Expected"),
        ("After Talks", "After Plans"),
    ],
)
async def test_passive_pair_keeps_legacy_match(first: str, second: str) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=FULL_ALIASES
    )
    for i, headline in enumerate(
        [
            f"Uber Rival {first} To Be Acquired By Alphabet",
            f"Spotify Competitor {second} To Be Bought By Alphabet",
        ]
    ):
        (up,) = await feed(cl, clock, make_article(headline, "GOOGL", T0 + i * M))
        assert up.is_new is (i == 0) and up.story.event_type is EventType.MA_ACQUIRER


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "headline",
    [
        "TikTok rival Triller agrees to be acquired by Microsoft",
        "UPDATE 2-TikTok competitor Triller agrees to be acquired by Microsoft",
        "Microsoft to acquire TikTok rival Triller",
    ],
)
async def test_rival_descriptor_keeps_main_counterparty(headline: str, reverse: bool) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    pair = ["Microsoft to acquire TikTok", headline]
    if reverse:
        pair.reverse()
    for i, title in enumerate(pair):
        (up,) = await feed(cl, clock, make_article(title, "MSFT", T0 + i * M))
        assert up.is_new is (i == 0 or not headline.startswith("Microsoft"))
        assert up.story.event_type is EventType.MA_ACQUIRER
    (up,) = await feed(cl, clock, make_article("Microsoft to buy Triller", "MSFT", T0 + 2 * M))
    assert up.is_new
    assert len(cl.stories("MSFT")) == (2 if headline.startswith("Microsoft") else 3)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other", ["EPS $0.62", "revenue $35 billion"])
@pytest.mark.parametrize(
    "phrase,eps_stories,revenue_stories",
    [
        ("strong sales drive $0.81 EPS", 2, 2),
        ("EPS rose to $0.81 Revenue Beats Estimates", 2, 2),
        ("revenue rose to $41 billion EPS misses estimates", 2, 2),
        ("EPS was $0.81", 2, 2),
        ("up from $0.48 in diluted EPS to $0.62", 1, 2),
        ("up from $30 billion in sales to $35 billion", 2, 1),
        ("revenue rose 20% from $30 billion to $36 billion", 2, 1),
        ("EPS climbed 18.5% from $0.72 to $0.85", 2, 2),
        ("revenue totals $41 billion", 2, 2),
        ("$35 billion in revenue was $2 billion above estimates", 2, 1),
        ("$0.62 in EPS was $0.12 above estimates", 1, 2),
        ("higher EPS from $41 billion revenue this quarter", 2, 2),
        ("higher sales from $0.81 EPS this quarter", 2, 2),
        ("sales shortfall $4 billion", 2, 2),
        ("EPS excludes $0.20", 2, 2),
        ("revenue hit $41 billion", 2, 2),
        ("sales drive $4 billion buyback", 2, 2),
        ("higher sales lead to $0.81 EPS", 2, 2),
        ("revenue growth lifts earnings to $0.81 a share", 2, 2),
        ("improved sales lift $0.81 adjusted EPS", 2, 2),
        ("sales gains drive $0.75 to $0.81 diluted EPS", 2, 2),
        ("EPS growth accompanies $41 billion revenue", 2, 2),
        ("EPS beat follows $41B in net sales", 2, 2),
        ("revenue rose to $41 billion on EPS strength", 2, 2),
        ("$41 billion in revenue and $0.81 a share", 2, 2),
        ("EPS of $0.81 with a $35 billion buyback", 2, 1),
        ("$0.62 in charges and $41 billion sales", 1, 2),
        ("sales growth funds a $4 billion buyback", 2, 2),
        ("a $3 billion charge", 2, 2),
    ],
)
async def test_earnings_labels_attach_to_their_figure(
    phrase, eps_stories, revenue_stories, other, reverse
) -> None:
    cl, clock = make()
    titles = ["Nvidia Q3 earnings beat estimates as " + phrase, "Nvidia Q3 earnings: " + other]
    if reverse:
        titles.reverse()
    for i, title in enumerate(titles):
        (up,) = await feed(cl, clock, make_article(title, at=T0 + i * M))
        assert up.story.event_type is EventType.EARNINGS
    assert len(cl.stories()) == (eps_stories if other.startswith("EPS") else revenue_stories)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "phrase, other, stories",
    [
        ("revenue rose 20% from $30 billion to $36 billion", "revenue $42 billion", 2),
        ("forecast EPS raised from $0.72-$0.75 to $0.85-$0.90", "EPS $1.10", 2),
        ("forecast EPS raised from $0.72-$0.75 to $0.85-$0.90", "EPS $0.72", 1),
        ("from $30 billion in sales to $0.85 EPS, the key numbers", "EPS $0.72", 2),
        ("from $30 billion in sales to $0.85 EPS, the key numbers", "revenue $42 billion", 2),
        ("$0.81 per share up from $0.72", "EPS $0.62", 2),
        ("$35 billion revenue up from $30 billion", "revenue $30 billion", 1),
        ("up from $0.72 in diluted EPS to $0.85", "EPS $0.72", 1),
        ("up from $30 billion in sales to $35 billion", "revenue $30 billion", 1),
        ("EPS rose from $0.72 to $0.85", "EPS $0.72", 1),
        ("$35 billion in revenue was $2 billion above estimates", "revenue $2 billion", 1),
        ("$0.62 in EPS was $0.12 above estimates", "EPS $0.12", 1),
    ],
)
async def test_multiple_figures_keep_main_money_comparison(phrase, other, stories, reverse) -> None:
    cl, clock = make()
    titles = [f"Nvidia Q3 earnings: {phrase}", f"Nvidia Q3 earnings: {other}"]
    if reverse:
        titles.reverse()
    for i, title in enumerate(titles):
        await feed(cl, clock, make_article(title, at=T0 + i * M))
    assert len(cl.stories()) == stories


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "first, second",
    [
        (
            "raises guidance: revenue rises from $30 billion to $35 billion",
            "raises guidance: EPS $0.85",
        ),
        ("Q3 earnings: estimated EPS ranges from $0.72 to $0.85", "Q3 earnings: $0.72 EPS"),
        ("Q3 earnings: estimated EPS ranges from $0.72 to $0.85", "Q3 earnings: $0.85 EPS"),
        ("Q3 earnings: EPS raised from $0.72-$0.75 to $0.85-$0.90", "Q3 earnings: $0.85 EPS"),
        ("Q3 earnings: EPS raised from $0.72-$0.75 to $0.85-$0.90", "Q3 earnings: $0.90 EPS"),
    ],
)
async def test_matching_interval_and_guidance_reports(first, second, reverse) -> None:
    cl, clock = make()
    phrases = (second, first) if reverse else (first, second)
    for i, phrase in enumerate(phrases):
        await feed(cl, clock, make_article(f"Nvidia {phrase}", at=T0 + i * M))
    assert len(cl.stories()) == (2 if first.startswith("raises guidance") else 1)


@pytest.mark.parametrize("reverse", [False, True])
async def test_unknown_earnings_money_keeps_main_semantic_match(reverse: bool) -> None:
    titles = ["Nvidia Q3 earnings include a $2 billion charge", "Nvidia sets aside $2 billion"]
    if reverse:
        titles.reverse()
    emb = FixtureEmbedder.from_texts(
        {
            titles[0].lower(): [1.0, 0.0],
            titles[1].lower(): [0.7, math.sqrt(1 - 0.49)],
        },
        name="minilm",
    )
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), emb, ClusteringSettings(), clock, aliases=ALIASES)
    for i, title in enumerate(titles):
        await feed(cl, clock, make_article(title, at=T0 + i * M))
    assert len(cl.stories()) == 1


@pytest.mark.parametrize("other", ["EPS $0.62", "revenue $21 billion"])
async def test_following_metric_clause_does_not_steal_label(other: str) -> None:
    cl, clock = make()
    prefix = "Nvidia Q3 earnings: "
    await feed(
        cl, clock, make_article(prefix + "EPS rose to $0.81 Net Sales Rose to $35 Billion", "NVDA")
    )
    (up,) = await feed(cl, clock, make_article(prefix + other, "NVDA", T0 + M))
    assert up.is_new


@pytest.mark.parametrize(
    "metric, explicit",
    [
        ("EPS climbs to $0.81 on sales growth", False),
        ("earnings per share rose to $0.81 as revenue grew", False),
        ("revenue rises to $35 billion on EPS beat", False),
        ("EPS of $0.81", True),
        ("$0.81 EPS", True),
        ("revenue of $35 billion", True),
        ("$0.81 a share on sales growth", False),
        ("$0.81 adjusted EPS", True),
        ("EPS rose from $0.52 to $0.81", False),
        ("revenue climbed from $28 billion to $35 billion", False),
    ],
)
@pytest.mark.parametrize("conflict", [False, True])
async def test_explicit_metric_wins_over_incidental_context(metric, explicit, conflict) -> None:
    cl, clock = make()
    prefix = "Nvidia Q3 earnings beat estimates as "
    first = make_article(prefix + metric, "NVDA")
    await feed(cl, clock, first)
    if metric.startswith("revenue"):
        other = "revenue $24 billion" if conflict else "EPS $0.81"
    else:
        other = "EPS $0.62" if conflict else "revenue $35 billion"
    (up,) = await feed(cl, clock, make_article(prefix + other, "NVDA", T0 + M, outlet="cnbc"))
    assert up.is_new
    assert len(rendered(cl)) == (2 if conflict or not explicit else 1)


@pytest.mark.parametrize(
    "subject, expected",
    [
        ("Electronic Arts", EventType.TAKEOVER_TARGET),
        ("Electronic Arts Inc.", EventType.TAKEOVER_TARGET),
        ("EA", EventType.TAKEOVER_TARGET),
        ("Electronic", EventType.TAKEOVER_TARGET),
        ("Electronic Arts competitor Sega", EventType.TAKEOVER_TARGET),
        ("Electronic Arts rival", EventType.TAKEOVER_TARGET),
        ("FIFA", EventType.TAKEOVER_TARGET),
    ],
)
@pytest.mark.parametrize(
    "action", ["agrees to be taken private", "receives a $12B takeover bid from Silver Lake"]
)
async def test_configured_company_as_bid_subject(subject, expected, action) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(),
        HashingEmbedder(),
        ClusteringSettings(),
        clock,
        aliases={"EA": ["Electronic Arts Inc.", "FIFA"]},
    )
    (update,) = await feed(cl, clock, make_article(f"{subject} {action}", "EA"))
    assert update.story.event_type is expected


@pytest.mark.parametrize("priced", [False, True])
async def test_updated_headline_refreshes_the_per_ticker_counterparty(priced) -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    url = "https://www.reuters.com/deal-1"
    await feed(cl, clock, make_article("Zynga agrees to be acquired by Microsoft", "MSFT", url=url))
    corrected = PASSIVE + (" for $69 billion" if priced else "")
    await feed(cl, clock, make_article(corrected, "MSFT", url=url))
    (up,) = await feed(cl, clock, make_article(ACTIVE, "MSFT", T0 + M, outlet="cnbc"))
    assert up.is_new
    assert len(rendered(cl, "MSFT")) == (1 if priced else 2)


# ------------------------------------------------------------ O-64(d): EPS vs revenue
async def test_eps_and_revenue_earnings_headlines_stay_one_story() -> None:
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    await feed(cl, clock, make_article("Nvidia Q3 earnings beat estimates, EPS $0.81", "NVDA"))
    (up,) = await feed(
        cl,
        clock,
        make_article(
            "Nvidia Q3 earnings beat estimates, revenue $35.1 billion",
            "NVDA",
            T0 + M,
            outlet="cnbc",
        ),
    )
    assert up.is_new and len(cl.stories("NVDA")) == 2
    assert len(rendered(cl)) == 1
    (up,) = await feed(
        cl,
        clock,
        make_article(
            "Nvidia Q3 earnings beat estimates, EPS $0.62", "NVDA", T0 + 2 * M, outlet="wsj"
        ),
    )
    assert up.is_new, "a different EPS figure is still a money conflict"


@pytest.mark.parametrize(
    "first, second, third",
    [
        ("revenue $35 billion", "EPS $0.81", "EPS $0.62"),
        ("EPS $0.81", "revenue $35 billion", "revenue $21 billion"),
    ],
)
async def test_cross_metric_merge_keeps_later_same_metric_conflict(first, second, third):
    cl, clock = make()
    for i, phrase in enumerate((first, second, third)):
        article = make_article("Nvidia Q3 earnings: " + phrase, at=T0 + i * M)
        (update,) = await feed(cl, clock, article)
        assert update.is_new
        if i == 1:
            assert len(rendered(cl)) == 1
    assert [len(s.article_ids) for s in cl.stories()] == [1, 1, 1]
    assert len(rendered(cl)) == 3


# ------------------------------------------------------------ review round 1, findings 5 and 6
FULL_ALIASES = {
    "MSFT": ["Microsoft", "Microsoft Corp"],
    "NVDA": ["Nvidia", "NVIDIA Corp"],
    "GOOGL": ["Alphabet", "Google"],
}


@pytest.mark.parametrize("priced", [False, True])
async def test_deal_merges_when_the_other_watched_company_is_named_by_ticker(priced) -> None:
    """ "Microsoft" in one headline and "MSFT" in the other are one acquirer: the NVDA side
    (target) and the MSFT side (acquirer) each stay one story."""
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=FULL_ALIASES
    )
    active = make_article("Microsoft to acquire Nvidia for $500 billion", ("MSFT", "NVDA"))
    passive = make_article(
        "Nvidia agrees to be acquired by MSFT" + (" for $500 billion" if priced else ""),
        ("MSFT", "NVDA"),
        T0 + M,
        outlet="cnbc",
    )
    await feed(cl, clock, active)
    ups = await feed(cl, clock, passive)
    assert [u.is_new for u in ups] == [True, True]
    check_deal_roles(cl, "NVDA", priced)


@pytest.mark.parametrize(
    ("company", "other"),
    [
        ("Apple", "Tim Hortons"),
        ("Apple", "iPhone"),
        ("Nvidia", "Jensen Group"),
        ("Microsoft", "Satya Holdings"),
        ("Microsoft", "Azure Power"),
        ("Amazon", "AWS"),
        ("Google", "YouTube"),
    ],
)
async def test_relevance_alias_is_not_a_deal_counterparty_synonym(company: str, other: str) -> None:
    clock = FakeClock(T0)
    aliases = {t.symbol: [t.company, *t.aliases] for t in DEFAULT_TICKERS}
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=aliases)
    await feed(cl, clock, make_article(f"Oracle to acquire {company}", "ORCL"))
    (up,) = await feed(cl, clock, make_article(f"Oracle to acquire {other}", "ORCL", T0 + M))
    assert up.is_new and len(cl.stories("ORCL")) == 2


@pytest.mark.parametrize("priced", [False, True])
async def test_deal_merges_when_the_counterparty_has_two_names(priced) -> None:
    """Google and Alphabet are one counterparty for MSFT, and one target story for GOOGL."""
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=FULL_ALIASES
    )
    a = make_article("Microsoft to acquire Google for $2 trillion", ("MSFT", "GOOGL"))
    b = make_article(
        "Alphabet agrees to be acquired by Microsoft" + (" for $2 trillion" if priced else ""),
        ("MSFT", "GOOGL"),
        T0 + M,
        outlet="cnbc",
    )
    await feed(cl, clock, a)
    ups = await feed(cl, clock, b)
    assert [u.is_new for u in ups] == [True, True]
    check_deal_roles(cl, "GOOGL", priced)
    # a different target is still a different deal
    (up,) = await feed(
        cl, clock, make_article("Microsoft to acquire Zynga", "MSFT", T0 + 2 * M, outlet="wsj")
    )
    assert up.is_new


async def test_eps_figure_before_a_comma_is_not_read_as_revenue() -> None:
    """ "EPS of $0.81, revenue tops forecasts": the $0.81 is EPS, so the revenue headline of
    the same report merges and a different EPS still splits."""
    clock = FakeClock(T0)
    cl = Clusterer(InMemoryStore(), HashingEmbedder(), ClusteringSettings(), clock, aliases=ALIASES)
    first = "Nvidia Q3 earnings beat estimates, EPS of $0.81, revenue tops forecasts"
    await feed(cl, clock, make_article(first, "NVDA"))
    (up,) = await feed(
        cl,
        clock,
        make_article(
            "Nvidia Q3 earnings beat estimates, revenue $35.1 billion",
            "NVDA",
            T0 + M,
            outlet="cnbc",
        ),
    )
    assert up.is_new and len(cl.stories("NVDA")) == 2
    assert len(rendered(cl)) == 1
    (up,) = await feed(
        cl,
        clock,
        make_article(
            "Nvidia Q3 earnings beat estimates, EPS of $0.62, revenue tops forecasts",
            "NVDA",
            T0 + 2 * M,
            outlet="wsj",
        ),
    )
    assert up.is_new, "a different EPS figure is still a money conflict"


# ------------------------------------------------------------------ doubt [O-83, O-86]
def make_watched() -> tuple[Clusterer, FakeClock]:
    clock = FakeClock(T0)
    cl = Clusterer(
        InMemoryStore(),
        HashingEmbedder(),
        ClusteringSettings(),
        clock,
        aliases={t.symbol: [t.company, *t.aliases] for t in DEFAULT_TICKERS},
        executives={t.symbol: t.executives for t in DEFAULT_TICKERS},
    )
    return cl, clock


@pytest.mark.parametrize("reverse", [False, True])
async def test_a_suppliers_forecast_never_confirms_the_companys_own(reverse: bool) -> None:
    cl, clock = make_watched()
    titles = ["Nvidia cuts revenue forecast", "Nvidia-backed CoreWeave cuts full-year forecast"]
    if reverse:
        titles.reverse()
    for i, title in enumerate(titles):
        await feed(cl, clock, make_article(title, at=T0 + i * M, outlet=("reuters", "wsj")[i]))
    got = {s.headline: (s.flags, s.tier1_outlets_30m) for s in cl.stories("NVDA")}
    assert got == {
        "Nvidia cuts revenue forecast": ([], 1),
        "Nvidia-backed CoreWeave cuts full-year forecast": (["about_other"], 1),
    }


async def test_a_denial_joins_what_it_denies_and_later_news_starts_again() -> None:
    cl, clock = make_watched()
    report = make_article("Apple CEO John Ternus to step down", "AAPL", T0)
    await feed(cl, clock, report)
    denial = make_article(
        "Apple denies report that Ternus is leaving", "AAPL", T0 + 5 * M, outlet="wsj"
    )
    [update] = await feed(cl, clock, denial)
    assert not update.is_new and update.story.flags == ["denial"]
    assert update.story.event_type is EventType.EXEC_EXIT
    # a late copy of the denied report changes nothing
    late = make_article("Apple chief Ternus is stepping down", "AAPL", T0 + 2 * M, outlet="cnbc")
    [update] = await feed(cl, clock, late)
    assert not update.is_new and update.story.flags == ["denial"]
    # but a report after the denial is new information
    [update] = await feed(
        cl, clock, make_article("Ternus resigns as Apple CEO", "AAPL", T0 + 60 * M, outlet="ap")
    )
    assert update.is_new and update.story.flags == []


async def test_lookup_results_join_only_with_the_same_event_type() -> None:
    cl, clock = make_watched()
    [seed] = await feed(cl, clock, make_article("US bans Nvidia H30 chip sales to China"))
    found = [
        make_article("Nvidia opens research centre in Vietnam", at=T0 + M, outlet="cnbc"),
        make_article("Washington bars Nvidia from selling H30 in China", at=T0 + M, outlet="wsj"),
    ]
    [update] = await cl.attach(seed.story.id, found)
    assert update.added_article_ids == (found[1].id,)
    assert [s.headline for s in update.story.sources] == [
        "US bans Nvidia H30 chip sales to China",
        "Washington bars Nvidia from selling H30 in China",
    ]
    # the one left out is forgotten, so the normal feed can still bring it as its own story
    [again] = await feed(cl, clock, found[0])
    assert again.is_new and again.story.id != seed.story.id
