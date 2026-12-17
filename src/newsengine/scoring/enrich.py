"""Enrichment trigger: on-demand outlet lookup for stories that might be heavy (ARCH 10.4)
[O-34, O-42, O-46, research 02 section 6].

A story is enriched when **either**

- it is heavy (N >= 55), or a story of a heavy type (S >= ``enrich_min_severity``) has met the
  1.5% early bar on ``move_since_news``, **or**
- it is a candidate heavy story: S >= 7 and N >= 40 [O-42]. An aggregator seed (a Yahoo or
  Finnhub item whose origin is unresolved) has no outlet weight, so a GOV_ACTION headline
  scores 9 x 0.85 x 0.7 = 53.6 and could never become heavy or critical without this.

Enrichment is one Google News RSS call (company name + event keywords, ``when:1h``) plus one
re-check ``enrich_recheck_min`` (15) minutes later, never more per story. It never blocks a
decision: :meth:`submit` only queues the story; the worker (:meth:`run_once` / :meth:`worker`)
makes the call later and hands the articles to ``on_result`` (P8a passes a callback that calls
``Clusterer.attach`` and re-evaluates the ticker), so the decision is taken first and taken
again when enrichment lands.

Articles found are normalised like any other (``news.normalise.to_article``), kept only when
the headline names the company (ticker, company name or alias), and timed at
``max(published_at, story.first_seen)``: a pickup the story's window already covers counts
toward V, a late one does not (``count_outlets`` window, research 03 s4.2).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from newsengine.clock import Clock
from newsengine.config import Settings, TickerConfig
from newsengine.logging import get_logger
from newsengine.models import Article, NewsItem, Story
from newsengine.news.normalise import to_article
from newsengine.prices.book import PriceState
from newsengine.providers.base import OutletEnricher
from newsengine.scoring.score import move_since_news
from newsengine.taxonomy import SPEC, VELOCITY_WINDOW, EventType

log = get_logger(__name__)

OnResult = Callable[[Story, list[Article]], Awaitable[None]]
MAX_CALLS = 2  # the first lookup and one re-check

# Search words per event type (Google News query syntax).
KEYWORDS: dict[EventType, str] = {
    EventType.TAKEOVER_TARGET: "(acquire OR acquisition OR takeover OR buyout OR bid)",
    EventType.GOV_ACTION: "(ban OR sanctions OR export OR antitrust OR regulator OR probe)",
    EventType.GUIDANCE: "(guidance OR outlook OR forecast)",
    EventType.EXEC_EXIT: "(CEO OR CFO OR resigns OR steps down OR departure)",
    EventType.EARNINGS: "(earnings OR results OR revenue OR quarter)",
    EventType.MAJOR_LEGAL: "(lawsuit OR sued OR court OR verdict OR settlement)",
    EventType.MA_ACQUIRER: "(acquire OR acquisition OR deal)",
    EventType.SECURITY_INCIDENT: "(breach OR hack OR cyberattack OR outage)",
}
_CORP_SUFFIX = re.compile(r"[,.]?\s+(corporation|corp|inc|incorporated|ltd|plc|co)\.?$", re.I)


def short_name(company: str) -> str:
    """'NVIDIA Corporation' -> 'NVIDIA'; 'Amazon.com, Inc.' -> 'Amazon.com'."""
    name = company.strip()
    while True:
        new = _CORP_SUFFIX.sub("", name).strip().rstrip(",")
        if new == name:
            return name
        name = new


@dataclass
class _Entry:
    story: Story
    calls: int = 0
    first_at: datetime | None = None
    queued: bool = False


class EnrichmentTrigger:
    def __init__(
        self,
        enricher: OutletEnricher,
        queue_size: int,
        clock: Clock,
        *,
        cfg: Settings,
        on_result: OnResult | None = None,
    ) -> None:
        self.enricher = enricher
        self.clock = clock
        self.cfg = cfg
        self.on_result = on_result
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=max(1, queue_size))
        self.recheck_after = timedelta(minutes=self.cfg.scoring.enrich_recheck_min)
        self._entries: dict[str, _Entry] = {}
        self._tickers: dict[str, TickerConfig] = {t.symbol: t for t in self.cfg.tickers}

    # ------------------------------------------------------------ decision side (sync)
    def calls(self, story_id: str) -> int:
        e = self._entries.get(story_id)
        return 0 if e is None else e.calls

    def wants(self, story: Story, n: float, price_state: PriceState | None = None) -> bool:
        """The ARCH 10.4 rule alone, ignoring how often the story was already enriched."""
        sc = self.cfg.scoring
        severity = SPEC[story.event_type].severity
        if n >= sc.heavy_news:
            return True
        if severity >= sc.enrich_min_severity and n >= sc.enrich_min_score:
            return True  # candidate heavy [O-42]
        if severity >= sc.enrich_min_severity and price_state is not None:
            msn = move_since_news(story, price_state.price)
            if msn is not None and abs(msn) >= self.cfg.price.early_bar_pct:
                return True  # heavy type past the early bar
        return False

    def should_enrich(self, story: Story, n: float, price_state: PriceState | None = None) -> bool:
        """True when the rule fires and the story was never looked up or queued."""
        e = self._entries.get(story.id)
        if e is not None and (e.calls > 0 or e.queued):
            return False
        return self.wants(story, n, price_state)

    def submit(self, story: Story, n: float, price_state: PriceState | None = None) -> bool:
        """Queue the first lookup if :meth:`should_enrich`. Never waits: a full queue drops
        the request (logged) and a later evaluation may queue it again."""
        if not self.should_enrich(story, n, price_state):
            return False
        return self._enqueue(story)

    def _enqueue(self, story: Story) -> bool:
        e = self._entries.setdefault(story.id, _Entry(story.model_copy(deep=True)))
        e.story = story.model_copy(deep=True)
        try:
            self.queue.put_nowait(story.id)
        except asyncio.QueueFull:
            log.warning("enrich.queue_full", story=story.id)
            return False
        e.queued = True
        return True

    def schedule_rechecks(self, now: datetime) -> list[str]:
        """Queue the one re-check of every story whose first lookup is 15+ min old."""
        out = []
        for sid, e in self._entries.items():
            if e.calls != 1 or e.queued or e.first_at is None:
                continue
            if now - e.first_at >= self.recheck_after and self._enqueue(e.story):
                out.append(sid)
        return out

    # ------------------------------------------------------------ worker side (async)
    def query_for(self, story: Story) -> str:
        tc = self._tickers.get(story.ticker.upper())
        name = short_name(tc.company) if tc is not None else story.ticker
        words = KEYWORDS.get(story.event_type, "")
        return f'"{name}" {words}'.strip()

    def _names(self, ticker: str) -> list[str]:
        tc = self._tickers.get(ticker.upper())
        names = [ticker]
        if tc is not None:
            names += [short_name(tc.company), *tc.aliases]
        return [n for n in names if n]

    def _mentions(self, headline: str, names: Sequence[str]) -> bool:
        return any(
            re.search(rf"(?<!\w){re.escape(n)}(?!\w)", headline, re.IGNORECASE) for n in names
        )

    async def enrich(self, story: Story) -> list[Article]:
        """One lookup for ``story`` (the first, or the re-check once it is due). Returns the
        relevant articles found; ``[]`` when the budget is used, the re-check is not due yet,
        or the enricher failed (logged; enrichment is best effort, D-02)."""
        now = self.clock.now()
        e = self._entries.setdefault(story.id, _Entry(story.model_copy(deep=True)))
        if e.calls >= MAX_CALLS:
            return []
        if e.calls == 1 and e.first_at is not None and now - e.first_at < self.recheck_after:
            return []
        e.calls += 1
        if e.first_at is None:
            e.first_at = now
        since = story.first_seen - VELOCITY_WINDOW
        try:
            items = await self.enricher.outlets_for(self.query_for(story), since)
        except Exception as exc:  # a failed lookup never breaks decisions (D-02)
            log.warning("enrich.failed", story=story.id, error=type(exc).__name__)
            return []
        names = self._names(story.ticker)
        out: list[Article] = []
        for item in items:
            if not self._mentions(item.headline, names):
                continue
            art = self._article(item, story)
            if art is not None:
                out.append(art)
        log.info("enrich.done", story=story.id, call=e.calls, found=len(out), raw=len(items))
        return out

    def _article(self, item: NewsItem, story: Story) -> Article | None:
        t = max(item.published_at, story.first_seen)
        item = item.model_copy(
            update={"tickers": (story.ticker,), "published_at": t, "first_seen_at": t}
        )
        art = to_article(item, self.clock)
        if art is None:
            return None
        art.story_ids = {story.ticker: story.id}
        art.flags = [*art.flags, "enrichment"]
        return art

    async def run_once(self) -> int:
        """Process every queued lookup now; returns how many ran."""
        done = 0
        while not self.queue.empty():
            sid = self.queue.get_nowait()
            await self._process(sid)
            done += 1
        return done

    async def worker(self) -> None:
        """Forever: take the next queued story, look it up, hand over the result (P8a runs
        this as a supervised task)."""
        while True:
            sid = await self.queue.get()
            await self._process(sid)

    async def _process(self, sid: str) -> None:
        e = self._entries.get(sid)
        if e is None:
            return
        e.queued = False
        articles = await self.enrich(e.story)
        if self.on_result is not None:
            await self.on_result(e.story, articles)
