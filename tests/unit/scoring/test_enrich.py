"""Enrichment trigger (BUILD_PLAN P6b, ARCH 10.4) [O-34, O-42, O-46]."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta

import pytest

from newsengine.clock import FakeClock
from newsengine.cluster.clusterer import Clusterer
from newsengine.cluster.embedder import HashingEmbedder
from newsengine.config import ClusteringSettings
from newsengine.models import Article, NewsItem, Story, Tier
from newsengine.scoring.decide import Decider
from newsengine.scoring.enrich import EnrichmentTrigger, short_name
from newsengine.scoring.score import judge
from newsengine.store.memory import InMemoryStore
from newsengine.taxonomy import EventType
from tests.fakes.prices import et
from tests.fakes.scenarios import CAL, price_state, settings
from tests.fakes.stories import story
from tests.unit.cluster.helpers import make_article

E = EventType
CFG = settings()
T0 = et(2026, 12, 17, 10, 0)
M = timedelta(minutes=1)


class FakeEnricher:
    """Google News stand-in: returns scripted items, counts calls, optionally slow."""

    name = "google_news"

    def __init__(
        self,
        clock: FakeClock,
        items: Sequence[NewsItem] = (),
        *,
        delay_s: float = 0.0,
        fail: bool = False,
    ) -> None:
        self.clock = clock
        self.items = list(items)
        self.delay_s = delay_s
        self.fail = fail
        self.calls: list[tuple[str, datetime]] = []

    async def outlets_for(self, query: str, since: datetime) -> list[NewsItem]:
        self.calls.append((query, since))
        if self.delay_s:
            await self.clock.sleep(self.delay_s)
        if self.fail:
            raise RuntimeError("google said no")
        return list(self.items)


def gnews(outlet: str, url: str, headline: str, at: datetime, now: datetime) -> NewsItem:
    return NewsItem(
        provider="google_news",
        url=f"https://news.google.com/rss/articles/{hashlib.sha256(url.encode()).hexdigest()}",
        headline=headline,
        outlet_label=outlet,
        published_at=at,
        first_seen_at=now,
        extra={"source_url": url},
    )


async def test_enrich_once_plus_one_recheck() -> None:
    clock = FakeClock(T0)
    fake = FakeEnricher(clock)
    trig = EnrichmentTrigger(fake, 8, clock, cfg=CFG)
    s = story(E.GUIDANCE, outlets=("reuters", "bloomberg"), primary=True, first_seen=T0)
    n = judge(s, CFG).n
    assert n >= 55
    assert trig.submit(s, n)
    assert not trig.submit(s, n)  # already queued
    assert await trig.run_once() == 1
    assert len(fake.calls) == 1
    assert not trig.submit(s, n)  # never a second first-lookup
    clock.advance(10 * 60)
    assert trig.schedule_rechecks(clock.now()) == []
    clock.advance(5 * 60)
    assert trig.schedule_rechecks(clock.now()) == [s.id]
    assert trig.schedule_rechecks(clock.now()) == []  # queued once
    await trig.run_once()
    assert len(fake.calls) == 2
    clock.advance(60 * 60)
    assert trig.schedule_rechecks(clock.now()) == []
    assert await trig.enrich(s) == []  # budget used: no third call, even when asked
    assert len(fake.calls) == 2
    query, since = fake.calls[0]
    assert query.startswith('"NVIDIA" ') and "guidance" in query
    assert since == T0 - timedelta(minutes=30)


async def test_candidate_heavy_aggregator_seed_enriched() -> None:
    clock = FakeClock(T0)
    store = InMemoryStore()
    cl = Clusterer(store, HashingEmbedder(), ClusteringSettings(), clock)
    seed = make_article(
        "US government bans Nvidia AI chip exports to China",
        at=T0,
        outlet="yahoo",
        url="https://finance.yahoo.com/news/us-bans-nvidia-ai-chip-exports-123.html",
    )
    assert seed.outlet_id == "yahoo"
    (upd,) = await cl.ingest([seed])
    s = upd.story
    assert s.event_type is E.GOV_ACTION and s.weighted_outlets_30m == 0
    v = judge(s, CFG)
    assert v.n == pytest.approx(53.55) and not v.heavy and v.enrich  # "53.6"

    now = T0 + 55 * M
    clock.advance(55 * 60)
    items = [
        gnews(
            "Reuters",
            "https://www.reuters.com/tech/us-bans-nvidia-exports",
            "US bans Nvidia AI chip exports to China",
            T0 + 8 * M,
            now,
        ),
        gnews(
            "Bloomberg",
            "https://www.bloomberg.com/news/nvidia-export-ban",
            "Nvidia Hit by New US Export Ban on China Chips",
            T0 + 20 * M,
            now,
        ),
        gnews(  # off topic: dropped by the name check
            "CNBC", "https://www.cnbc.com/markets-wrap", "Stocks close higher on Fed hopes", T0, now
        ),
        gnews(  # outside the 30 min window: kept as a member, adds no V
            "CNBC",
            "https://www.cnbc.com/nvidia-ban-explainer",
            "What the Nvidia export ban means",
            T0 + 50 * M,
            now,
        ),
    ]
    landed: list[tuple[Story, list[Article]]] = []

    async def on_result(st: Story, arts: list[Article]) -> None:
        landed.append((st, arts))
        await cl.attach(st.id, arts)

    trig = EnrichmentTrigger(FakeEnricher(clock, items), 4, clock, cfg=CFG, on_result=on_result)
    assert trig.submit(s, v.n)
    await trig.run_once()
    (_, arts) = landed[0]
    assert {a.outlet_id for a in arts} == {"reuters", "bloomberg", "cnbc"}
    assert all(a.story_ids == {"NVDA": s.id} for a in arts)
    after = cl.stories("NVDA")[0]
    assert after.id == s.id and after.first_seen == s.first_seen
    assert after.tier1_outlets_30m == 2 and after.weighted_outlets_30m == 2.0
    v2 = judge(after, CFG)
    assert v2.heavy and v2.critical


async def test_low_severity_not_enriched() -> None:
    clock = FakeClock(T0)
    fake = FakeEnricher(clock)
    trig = EnrichmentTrigger(fake, 4, clock, cfg=CFG)
    product = story(E.PRODUCT, outlets=("reuters", "bloomberg", "cnbc"), first_seen=T0)
    assert judge(product, CFG).n < 40  # S = 3 caps N at 30
    n = 45.0  # the BUILD_PLAN case: even at N 45 a PRODUCT story (S 3 < 7) is not enriched
    assert not trig.should_enrich(product, n)
    moved = price_state("NVDA", 3.0, T0 + 5 * M)
    product.first_seen_price = 100.0
    assert not trig.should_enrich(product, n, moved)  # S = 3: the early bar does not count
    assert not trig.submit(product, n)
    assert await trig.run_once() == 0
    assert fake.calls == []


async def test_heavy_type_past_early_bar_enriched() -> None:
    clock = FakeClock(T0)
    trig = EnrichmentTrigger(FakeEnricher(clock), 4, clock, cfg=CFG)
    legal = story(E.MAJOR_LEGAL, confidence=0.6, first_seen=T0, first_seen_price=100.0)
    n = judge(legal, CFG).n  # 29.4: neither heavy nor a candidate
    assert not trig.should_enrich(legal, n, price_state("NVDA", 0.5, T0 + M))
    assert trig.should_enrich(legal, n, price_state("NVDA", 1.6, T0 + M))


async def test_decision_not_blocked_by_enrichment() -> None:
    clock = FakeClock(T0)
    slow = FakeEnricher(
        clock,
        [
            gnews("Reuters", "https://www.reuters.com/x", "US bans Nvidia chips", T0, T0),
            gnews("Bloomberg", "https://www.bloomberg.com/y", "Nvidia export ban", T0, T0),
        ],
        delay_s=60,
    )
    results: list[list[Article]] = []

    async def on_result(st: Story, arts: list[Article]) -> None:
        results.append(arts)

    trig = EnrichmentTrigger(slow, 4, clock, cfg=CFG, on_result=on_result)
    decider = Decider(CFG, CAL)
    s = story(E.GOV_ACTION, first_seen=T0, first_seen_price=100.0)  # aggregator seed
    st = price_state("NVDA", 0.1, T0 + M)
    assert trig.submit(s, judge(s, CFG, [s]).n)
    task = asyncio.create_task(trig.run_once())
    await asyncio.sleep(0)  # the worker is now waiting on the slow enricher
    assert len(slow.calls) == 1 and not task.done()
    cands = decider.evaluate("NVDA", T0 + M, st, [s])  # answers at once, same fake time
    assert clock.now() == T0
    assert [c.tier for c in cands] == [Tier.DIGEST]
    clock.advance(60)
    await task
    assert results and len(results[0]) == 2


async def test_enricher_failure_is_quiet() -> None:
    clock = FakeClock(T0)
    fake = FakeEnricher(clock, fail=True)
    got: list[list[Article]] = []

    async def on_result(st: Story, arts: list[Article]) -> None:
        got.append(arts)

    trig = EnrichmentTrigger(fake, 4, clock, cfg=CFG, on_result=on_result)
    s = story(E.TAKEOVER_TARGET, first_seen=T0)
    assert trig.submit(s, judge(s, CFG).n)
    await trig.run_once()
    assert got == [[]] and trig.calls(s.id) == 1


async def test_full_queue_drops_without_waiting() -> None:
    clock = FakeClock(T0)
    trig = EnrichmentTrigger(FakeEnricher(clock), 1, clock, cfg=CFG)
    a = story(E.GUIDANCE, story_id="a", primary=True, first_seen=T0)
    b = story(E.GUIDANCE, story_id="b", primary=True, first_seen=T0)
    assert trig.submit(a, 60.0)
    assert not trig.submit(b, 60.0)  # queue full: dropped now, may be queued later
    await trig.run_once()
    assert trig.submit(b, 60.0)


async def test_worker_processes_queue() -> None:
    clock = FakeClock(T0)
    fake = FakeEnricher(clock)
    trig = EnrichmentTrigger(fake, 4, clock, cfg=CFG)
    trig.submit(story(E.GUIDANCE, primary=True, first_seen=T0), 60.0)
    task = asyncio.create_task(trig.worker())
    for _ in range(5):
        await asyncio.sleep(0)
    task.cancel()
    assert len(fake.calls) == 1


def test_short_name() -> None:
    assert short_name("NVIDIA Corporation") == "NVIDIA"
    assert short_name("Amazon.com, Inc.") == "Amazon.com"
    assert short_name("Alphabet Inc.") == "Alphabet"
