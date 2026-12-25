"""Read models built from the Store, the PriceBook and the snapshot (ARCH 13) [D-02, D-04].

Reads never call a provider and never call the summariser: everything here comes from
memory (the engine's PriceBook, restored from the snapshot at start) or the Store. A ticker
with no price at all is still listed (``freshness="none"``, ``stale=True``), so the screen
is never blank (D-02).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from newsengine.alerts.composer import SESSION_SHORT
from newsengine.alerts.presentation import present_direction
from newsengine.api.schemas import (
    AlertView,
    DigestView,
    PriceHistory,
    SessionPrice,
    StoryView,
    TickerDetail,
    TickerView,
)
from newsengine.digest.builder import SUPERSEDED, DigestBuilder
from newsengine.models import (
    Alert,
    Freshness,
    LatestPrice,
    ReasonStatus,
    Story,
    Tier,
)
from newsengine.scoring.cause import cause_order, quotable
from newsengine.scoring.score import judge

if TYPE_CHECKING:
    from newsengine.engine.pipeline import Engine
    from newsengine.store.base import Store

STORY_WINDOW = timedelta(hours=24)
HISTORY_WINDOW = timedelta(days=7)
WHY_WINDOW = timedelta(hours=24)
TOP_STORIES = 3
MAX_PRICE_POINTS = 5000  # 72 h at one poll a minute is 4320


class Views:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.settings = engine.settings
        self.clock = engine.clock

    @property
    def store(self) -> Store:
        return self.engine.read_store

    # ------------------------------------------------------------ prices
    async def _latest(self, sym: str, now: datetime) -> LatestPrice | None:
        lp = self.engine.book.latest_view(sym, now)
        stored = await self.store.latest(sym)  # restored from the snapshot, or last write
        if stored is None or (lp is not None and lp.as_of >= stored.as_of):
            return lp
        age = max(0.0, (now - stored.as_of).total_seconds())
        session = self.engine.calendar.session_at(now)
        fresh = self.engine.book.freshness(session, age, stored.source)
        return stored.model_copy(
            update={
                "age_s": age,
                "freshness": fresh,
                "stale": fresh is not Freshness.FRESH,
                "session": session,
            }
        )

    async def ticker_view(self, sym: str, now: datetime | None = None) -> TickerView:
        now = now or self.clock.now()
        cfg = self.settings.ticker(sym)
        lp = await self._latest(sym, now)
        session = self.engine.calendar.session_at(now)
        if lp is None:
            return TickerView(
                symbol=sym,
                company=cfg.company if cfg else None,
                session=session,
                session_label=SESSION_SHORT[session],
                extended=session.value in ("pre", "post"),
            )
        return TickerView(
            symbol=sym,
            company=cfg.company if cfg else None,
            price=lp.price,
            as_of=lp.as_of,
            age_s=round(lp.age_s, 3),
            stale=lp.stale,
            freshness=lp.freshness.value,
            provider=lp.source,
            session=lp.session,
            session_label=SESSION_SHORT[lp.session],
            extended=lp.extended,
            move_day_pct=None if lp.move_day_pct is None else round(lp.move_day_pct, 4),
            ref_price=lp.prev_close,
            ref_time=lp.prev_close_time,
            ref_source=lp.ref_source,
            ref_provisional=lp.ref_provisional,
            confidence=lp.confidence.value,
        )

    async def state(self, now: datetime | None = None) -> list[TickerView]:
        now = now or self.clock.now()
        return [await self.ticker_view(sym, now) for sym in self.engine.symbols]

    def price_history(self, sym: str, since: datetime | None) -> PriceHistory | None:
        sym = sym.upper()
        if sym not in self.engine.symbols:
            return None
        rows = self.engine.book.history(sym, since, limit=MAX_PRICE_POINTS + 1)
        session_at = self.engine.calendar.session_at
        return PriceHistory(
            symbol=sym,
            points=[SessionPrice(t=t, p=p, s=session_at(t)) for t, p in rows[-MAX_PRICE_POINTS:]],
            truncated=len(rows) > MAX_PRICE_POINTS,
        )

    # ------------------------------------------------------------ stories
    def story_view(self, s: Story, history: list[Story]) -> StoryView:
        v = judge(s, self.settings, history)
        url = next((r.url for r in s.sources if r.headline == s.headline), None)
        if url is None and s.sources:
            url = s.sources[0].url
        return StoryView(
            id=s.id,
            ticker=s.ticker,
            event_type=s.event_type,
            status=s.status,
            headline=s.headline,
            one_line=s.one_line,
            url=url,
            first_seen=s.first_seen,
            last_seen=s.last_seen,
            outlets=list(s.outlets),
            sources=list(s.sources),
            corroboration=s.corroboration,
            unconfirmed=s.corroboration.value == "single_source",
            score=round(v.n, 2),
            heavy=v.heavy,
            critical=v.critical,
            alerted_tier=s.alerted_tier,
            first_seen_price=s.first_seen_price,
            article_count=len(s.article_ids),
        )

    async def stories(
        self,
        ticker: str | None,
        since: datetime | None,
        limit: int,
        now: datetime | None = None,
    ) -> list[StoryView]:
        now = now or self.clock.now()
        since = since or now - STORY_WINDOW
        found = await self.store.stories(since, ticker=ticker, limit=limit)
        history = await self.store.stories(since - HISTORY_WINDOW, ticker=ticker, limit=10_000)
        return [self.story_view(s, history) for s in found]

    async def top_stories(self, sym: str, now: datetime) -> list[StoryView]:
        views = await self.stories(sym, now - STORY_WINDOW, 200, now)
        views.sort(key=lambda v: (-(v.score or 0.0), -v.last_seen.timestamp(), v.id))
        return views[:TOP_STORIES]

    # ------------------------------------------------------------ detail
    async def last_alert(self, sym: str, now: datetime) -> Alert | None:
        rows = await self.store.alerts(since=now - WHY_WINDOW, symbol=sym, limit=10_000)
        # By when it was made: delivering a digest also stamps ``updated_at`` on its rows, and
        # those would then hide the newer alert that was pushed. A superseded row is one whose
        # story was pushed as another alert.
        rows = [a for a in rows if a.tier is not Tier.AMBIENT and SUPERSEDED not in a.delivered]
        if not rows:
            return None
        return present_direction(max(rows, key=lambda a: (a.created_at, a.updated_at, a.id)))

    async def ticker_detail(self, sym: str, now: datetime | None = None) -> TickerDetail | None:
        now = now or self.clock.now()
        sym = sym.upper()
        if sym not in self.engine.symbols:
            return None
        base = await self.ticker_view(sym, now)
        top = await self.top_stories(sym, now)
        last = await self.last_alert(sym, now)
        why, src = None, None
        # the same rules as beside a move: never a listicle, the best graded story first [O-80]
        lead = max((s for s in top if quotable(s)), key=cause_order, default=None)
        if last is not None and last.reason_status is not ReasonStatus.PENDING:
            why, src = last.reason, "alert"
        elif lead is not None:
            why, src = lead.one_line or lead.headline, "story"
            top = [lead, *(s for s in top if s is not lead)]  # ``why`` is about the first one
        return TickerDetail(
            **base.model_dump(),
            why=why,
            why_source=src,
            top_stories=top,
            last_alert=None if last is None else AlertView.of(last),
        )

    # ------------------------------------------------------------ digest
    async def digest(self, since: datetime | None, now: datetime | None = None) -> DigestView:
        """Built on demand from stored digest rows; stamps nothing, never calls Claude. An
        empty digest says why, so an empty list is never a silent mystery."""
        now = now or self.clock.now()
        builder = self.engine.digest_builder
        if self.store is not self.engine.store:  # local reads until startup completes [D-02]
            builder = DigestBuilder(
                self.store,
                self.engine.quiet,
                self.settings,
                article_for_url=self.engine.clusterer.article_for_url,
            )
        d = await builder.preview(since, now)
        note = None
        if not d.items:
            frm = (since or d.window_from).isoformat()
            rows = await self.store.alerts(
                since=since, tiers=[Tier.DIGEST, Tier.DIGEST_PRIORITY], limit=10_000
            )
            rows = [r for r in rows if r.created_at <= now]
            if rows:
                note = (
                    f"nothing pending since {frm}: {len(rows)} digest row(s) left out because "
                    "their story was already pushed as an alert"
                )
            else:
                note = f"nothing pending since {frm}: no digest-tier items"
        return DigestView(**d.model_dump(), note=note)
