"""Gap backfill after a wake or a restart (ARCH 3.2 steps 4 to 6) [D-10, O-09, O-41].

``Backfiller.run(since, until)``:

1. The window is capped at ``cap_h`` (72 h); older gaps are not fetched.
2. Prices: 5-minute bars per ticker from the first provider with ``Capability.BARS``
   (Alpaca, yfinance), through the price chain with ``reserve_ok`` so a backfill may use the
   10% daily quota reserve. Each bar becomes a quote stamped at the bar's end.
3. News: every primary plus the media fan-in, from each provider's own watermark (minus its
   overlap), up to ``until``, so an item published just before the lid closed is still found;
   items are timed as seen when they were published. A provider with ``get_gap`` (EDGAR) is
   asked for the whole gap that way. A provider that fails here reads the gap on a later poll
   (``late_news``) [O-87].
4. Bars and articles are replayed through the engine in time order, every candidate marked
   ``is_backfill``: the gates send them to the digest, never to a live push.
5. A price move that is still on at the end of the window is not filed in the digest: it is
   left to the live evaluation right after (it may push if it was not alerted before the
   sleep; the dedupe key and the rebuilt gate state stop a re-fire). A move that ended inside
   the gap (fell back under the re-arm level) is filed when it ends.

Nothing here publishes: backfilled rows reach Danny through the wake digest.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.market.sessions import is_extended
from newsengine.models import (
    Article,
    IngestState,
    NewsItem,
    PriceBar,
    PriceQuote,
    PriceTick,
    Tier,
    ny_date,
)
from newsengine.news.poller import state_key
from newsengine.prices.book import PriceBook, PriceState
from newsengine.providers.base import Capability, NewsProvider, PriceProvider
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import AllProvidersFailed, Offline
from newsengine.scoring.candidates import DIGEST_ROW_LEVEL, AlertCandidate, direction_of
from newsengine.scoring.decide import Decider
from newsengine.scoring.gates import AlertGates
from newsengine.store.base import Store

if TYPE_CHECKING:
    from newsengine.engine.pipeline import Engine

log = get_logger(__name__)

BAR_RES = "5m"
BAR_STEP = timedelta(minutes=5)


@dataclass
class BackfillReport:
    since: datetime
    until: datetime
    capped: bool = False
    bars: int = 0
    articles: int = 0
    rows: int = 0  # digest rows created by the backfill
    left_live: int = 0  # moves still on at the end, left to the live evaluation
    providers: dict[str, str] = field(default_factory=dict)  # ticker or news -> provider
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "since": self.since.isoformat(),
            "until": self.until.isoformat(),
            "capped": self.capped,
            "bars": self.bars,
            "articles": self.articles,
            "rows": self.rows,
            "left_live": self.left_live,
            "errors": list(self.errors),
        }


class BackfillOffline(Exception):
    """The network was down while fetching the gap: nothing was replayed; try again later."""

    def __init__(self, report: BackfillReport) -> None:
        super().__init__(f"offline during backfill ({len(report.errors)} fetch errors)")
        self.report = report


class Backfiller:
    def __init__(
        self,
        engine: Engine,
        chains: Mapping[str, FailoverChain[Any]],
        store: Store,
        calendar: MarketCalendar,
        cap_h: float = 72.0,
    ) -> None:
        self.engine = engine
        self.chains = dict(chains)
        self.store = store
        self.calendar = calendar
        self.cap = timedelta(hours=cap_h)
        self._pending: dict[str, dict[int, tuple[AlertCandidate, datetime]]] = {}
        self._read: dict[str, datetime] = {}  # provider -> where its fetch started
        self._oldest: datetime | None = None  # nothing is fetched from before this
        self._frozen_since: dict[str, datetime] = {}  # the same, kept for a frozen gap
        self._fixed_window = False
        self._report: BackfillReport | None = None

    # ------------------------------------------------------------ fetch
    async def _bars(self, start: datetime, until: datetime, rep: BackfillReport) -> list[PriceBar]:
        chain = self.chains.get("price")
        if chain is None:
            return []
        out: list[PriceBar] = []
        for sym in self.engine.symbols:

            async def op(p: PriceProvider, sym: str = sym) -> list[PriceBar]:
                return await p.get_bars(sym, start, until, BAR_RES)

            try:
                bars, provider = await chain.call(op, Capability.BARS, reserve_ok=True)
            except (AllProvidersFailed, Offline) as exc:
                rep.errors.append(f"bars:{sym}:{type(exc).__name__}")
                log.warning("backfill.bars_failed", ticker=sym, error=type(exc).__name__)
                continue
            rep.providers[sym] = provider
            out.extend(bars)
        return out

    async def _since_for(self, name: str, start: datetime) -> datetime:
        poller = self.engine.news_poller
        if self._fixed_window:
            # a frozen gap is fetched for its own window: live polling may have moved the
            # watermarks past it, and the retry never depends on them
            since = self._frozen_since.get(name, start)
        else:
            st = await self.store.get_ingest_state(state_key(name))
            if st is None or st.watermark is None:
                return start
            # a source that failed in an earlier catch-up still owes that gap too
            since = poller.reach(name, st.watermark)
        return since if self._oldest is None else max(since, self._oldest)

    async def mark(self, name: str, until: datetime) -> None:
        """The catch-up gave up: live polling goes on from ``until``, and the frozen gap keeps
        the start its news would have been read from."""
        st = await self.store.get_ingest_state(state_key(name))
        if st is not None and st.watermark is not None:
            self._frozen_since[name] = self.engine.news_poller.reach(name, st.watermark)
        await self.engine.news_poller.hold(name, until)
        await self._mark(name, until)

    async def _mark(self, name: str, until: datetime) -> None:
        old = await self.store.get_ingest_state(state_key(name))
        await self.store.set_ingest_state(
            IngestState(
                key=state_key(name),
                last_success=until,
                watermark=until,
                cursor=old.cursor if old else None,
            )
        )

    async def _news(self, start: datetime, until: datetime, rep: BackfillReport) -> list[NewsItem]:
        poller = self.engine.news_poller
        tickers = self.engine.symbols
        items: list[NewsItem] = []
        for p in poller.primaries:
            if not p.capabilities:
                continue
            since = await self._since_for(p.name, start)
            fetch = getattr(p, "get_gap", p.get_news)
            try:
                got = await fetch(tickers, since, until)
            except Exception as exc:
                rep.errors.append(f"news:{p.name}:{type(exc).__name__}")
                continue
            items.extend(got)
            self._read[p.name] = since
        chain = self.chains.get("news")
        if chain is not None and chain.providers:

            async def op(p: NewsProvider) -> list[NewsItem]:
                asked[p.name] = await self._since_for(p.name, start)
                return await p.get_news(tickers, asked[p.name], until)

            asked: dict[str, datetime] = {}
            try:
                answers = await chain.fan_in(op, Capability.NEWS, n=poller.fan_in, reserve_ok=True)
            except (AllProvidersFailed, Offline) as exc:
                rep.errors.append(f"news:media:{type(exc).__name__}")
                answers = []
            for got, name in answers:
                items.extend(got)
                self._read[name] = asked[name]
        # a backfilled item would have been seen when it was published (outlet pickup
        # windows measure from there), never before the gap started
        return [
            i.model_copy(update={"first_seen_at": max(start, min(i.published_at, until))})
            for i in items
        ]

    # ------------------------------------------------------------ replay through the engine
    def _divert(self, c: AlertCandidate) -> bool:
        """Hold a ladder step back while its move is still on (filed when it ends)."""
        if c.origin != "ladder" or c.tier is not Tier.INTERRUPT:
            return False
        if c.ladder_level is None or c.ladder_level == DIGEST_ROW_LEVEL:
            return False
        held = self._pending.setdefault(c.ticker, {})
        at = c.observed_at or self.engine.clock.now()
        if c.ladder_level not in held:
            held[c.ladder_level] = (c, at)
        return True

    async def _file(self, ticker: str) -> None:
        held = self._pending.pop(ticker, {})
        for level in sorted(held):
            c, at = held[level]
            self._count([await self.engine.submit(c, at)])

    async def _bar_step(self, t: datetime, quotes: Sequence[PriceQuote]) -> None:
        eng = self.engine
        for q in quotes:
            eng.book.update(q)
        states = eng.observe_all(t)
        rearm = eng.gates.rearm
        for sym in eng.symbols:
            st = states[sym]
            held = self._pending.get(sym)
            if held and (
                st.move_day is None
                or abs(st.move_day) < rearm
                or any(
                    c.reference_type != st.reference_type or c.session_day != st.session_day
                    for c, _ in held.values()
                )
            ):
                await self._file(sym)  # the move ended inside the gap: file it now
            await eng.gates.observe_persist(sym, st, t, self.store)
        for sym in sorted({q.ticker for q in quotes}):
            results = await eng.evaluate(sym, t, is_backfill=True, divert=self._divert)
            self._count(results)

    def _count(self, results: Sequence[Any]) -> None:
        if self._report is not None:
            self._report.rows += sum(1 for r in results if r.action == "new")

    async def run(
        self, since: datetime, until: datetime, *, detached: bool = False
    ) -> BackfillReport:
        """Fetch the gap inside one network-gate cycle, then replay it.

        The fetches run in a gate cycle: if every attempt fails to connect, the gate goes
        offline (breaker failures rolled back, O-43) and :class:`BackfillOffline` is raised
        before anything is replayed or any watermark moves, so the caller keeps the catch-up
        and runs it again once the network is back (no gap is lost, D-10)."""
        start = max(since, until - self.cap)
        rep = BackfillReport(since=start, until=until, capped=until - since > self.cap)
        self._report = rep
        self._pending = {}
        self._read = {}
        self._oldest = until - self.cap
        self._fixed_window = detached
        netgate = self.engine.netgate
        if netgate.offline:
            raise BackfillOffline(rep)
        async with netgate.cycle():
            bars = await self._bars(start, until, rep)
            items = await self._news(start, until, rep)
        if netgate.offline:
            self._report = None
            raise BackfillOffline(rep)
        articles = await self.engine.news_poller.ingest(items)
        rep.bars, rep.articles = len(bars), len(articles)

        by_t: dict[datetime, list[PriceQuote]] = {}
        for b in bars:
            t = min(b.t + BAR_STEP, until)
            if t <= start:
                continue
            session = self.calendar.session_at(t)
            by_t.setdefault(t, []).append(
                PriceQuote(
                    ticker=b.symbol,
                    price=b.c,
                    observed_at=t,
                    fetched_at=t,
                    source="bars",
                    session=session,
                    is_extended=is_extended(session),
                    is_backfill=True,
                )
            )
        news_at: dict[datetime, list[Article]] = {}
        for a in articles:
            news_at.setdefault(max(start, a.published_at), []).append(a)
        if detached:
            await self._replay_detached(by_t, news_at)
            return await self._finish(rep, until)
        last_t: datetime | None = None
        for t in sorted({*by_t, *news_at}):
            if t in news_at:
                self._count(
                    await self.engine.on_news(news_at[t], t, is_backfill=True, divert=self._divert)
                )
            if t in by_t:
                quotes = sorted(by_t[t], key=lambda q: q.ticker)
                await self._bar_step(t, quotes)
                await self._ticks(quotes)
                last_t = t
        # moves still on at the end: left to the live evaluation [O-09, O-41]
        for sym in sorted(self._pending):
            end = self.engine.book.state(sym, last_t or until)
            keep: dict[int, tuple[AlertCandidate, datetime]] = {}
            for level, (c, at) in self._pending[sym].items():
                ongoing = (
                    end.move_day is not None
                    and end.session_day == c.session_day
                    and end.reference_type == c.reference_type
                    and direction_of(end.move_day) == c.direction
                    and abs(end.move_day) >= level
                )
                if ongoing:
                    rep.left_live += 1
                else:
                    keep[level] = (c, at)
            self._pending[sym] = keep
            await self._file(sym)
        self._pending = {}
        return await self._finish(rep, until)

    async def _finish(self, rep: BackfillReport, until: datetime) -> BackfillReport:
        self._report = None
        detached, self._fixed_window = self._fixed_window, False
        # watermarks move only once the gap is replayed; a late (frozen) gap never moves
        # them, live polling already did
        if detached:
            self._frozen_since = {}
        else:
            for name in self._read:
                await self._mark(name, until)
            await self.engine.news_poller.gap_done(until, self._read)
        log.info("backfill.done", **rep.as_dict())
        return rep

    async def late_news(self, articles: Sequence[Article], now: datetime) -> None:
        """Gap news from a source that failed in the catch-up and answers only now: the
        digest, at once, never a push. Price steps are left to the live evaluation."""
        if not articles:
            return
        await self.gap_news(articles, now)
        await self.engine.digest_if_due(now, woke=True)

    async def gap_news(self, articles: Sequence[Article], now: datetime) -> None:
        """Digest rows, never a push; price steps are left to the live evaluation."""
        await self.engine.on_news(
            articles, now, is_backfill=True, divert=lambda c: c.origin == "ladder"
        )

    async def _replay_detached(
        self,
        by_t: dict[datetime, list[PriceQuote]],
        news_at: dict[datetime, list[Article]],
    ) -> None:
        """A late backfill of a gap that live polling has already moved past (the catch-up
        failed and live polling resumed, D-02). The live PriceBook, Decider and gates are
        ahead of the gap, so its prices are judged on scratch copies: a fresh book that
        keeps only the known closes, a fresh Decider and fresh gates. Every row is
        ``is_backfill`` (digest only); the store's dedupe key stops a row the live gates
        already made. Gap news goes through the engine as backfill, never live."""
        eng = self.engine
        data = eng.book.to_snapshot()
        for raw in (data.get("tickers") or {}).values():
            ref = raw.get("ref")
            if ref:  # the pinned close stays known (as a dated close for its day)
                t = datetime.fromisoformat(ref["time"])
                closes = raw.setdefault("own_closes", [])
                closes.append([ny_date(t).isoformat(), ref["price"], ref["time"], ref["source"]])
            raw.update(last=None, history=[], ref=None, day=None, streaks=[], confirmed=[])
            raw.update(high_water=0.0, disagreement=False, ref_mismatch=False)
        book = PriceBook.from_snapshot(data, self.calendar, eng.settings)
        decider = Decider(eng.settings, self.calendar)
        states: dict[str, PriceState] = {}
        gates = AlertGates(
            eng.settings, eng.quiet, self.calendar, eng.clock, peers=lambda: dict(states)
        )
        for t in sorted({*by_t, *news_at}):
            if t in news_at:
                self._count(await eng.on_news(news_at[t], t, is_backfill=True))
            if t not in by_t:
                continue
            quotes = sorted(by_t[t], key=lambda q: q.ticker)
            for q in quotes:
                book.update(q)
            for sym in eng.symbols:
                states[sym] = book.state(sym, t)
                gates.observe(sym, states[sym], t)
            for q in quotes:
                for c in decider.evaluate(q.ticker, t, states[q.ticker], []):
                    res = await gates.submit(c.with_(is_backfill=True), t, self.store)
                    self._count([res])
            await self._ticks(quotes)

    async def _ticks(self, quotes: Sequence[PriceQuote]) -> None:
        try:
            await self.store.add_ticks(
                [
                    PriceTick(
                        ts=q.observed_at,
                        symbol=q.ticker,
                        source=q.source,
                        price=q.price,
                        session=q.session,
                    )
                    for q in quotes
                ]
            )
        except Exception as exc:  # the store never stops a backfill
            log.warning("backfill.ticks_failed", error=type(exc).__name__)
