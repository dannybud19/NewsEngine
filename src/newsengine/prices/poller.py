"""PricePoller: polls prices on the session cadence and writes ticks and latest state
(ARCH 3.1) [O-07, O-20, D-02, D-04].

Cadence: every 60 s from 04:00 to 20:00 ET on trading days (``Cadence.price``), nothing when
the market is closed (weekends, holidays, overnight): the cached state is served instead. The
engine forces one read when it starts or wakes then, so there is a price and a close.
Each ``tick(now)``:

1. ``PriceService.poll(tickers)`` (chain, cross-check, PriceBook update);
2. new provider observations become ``PriceTick`` rows (a frozen provider timestamp is not
   written twice);
3. every ticker's ``LatestPrice`` (with freshness, so a failed poll shows up as stale, never
   blank) is upserted.

A store failure is logged and polling carries on; the durable outbox (P9b) handles Mongo.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import datetime, timedelta

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.models import PriceQuote, PriceTick
from newsengine.prices.service import PriceService
from newsengine.scheduling import Cadence, run_periodic
from newsengine.store.base import Store

log = get_logger(__name__)

_IDLE_RECHECK = timedelta(hours=1)


class PricePoller:
    def __init__(
        self,
        service: PriceService,
        store: Store,
        calendar: MarketCalendar,
        cadence: Cadence,
        *,
        tickers: Sequence[str],
        rng: random.Random | None = None,
    ) -> None:
        self.service = service
        self.store = store
        self.calendar = calendar
        self.cadence = cadence
        self.tickers = [t.upper() for t in tickers]
        self.rng = rng or random.Random(0)
        self.polls = 0
        self._last_tick: dict[str, datetime] = {}

    def due_now(self, now: datetime) -> bool:
        return self.cadence.interval_for(self.calendar.session_at(now), now) is not None

    def next_due(self, now: datetime) -> datetime:
        """When to poll next: cadence (with seeded jitter) while open, else the next session
        change (04:00 ET on the next trading day)."""
        due = self.cadence.next_due(now, self.calendar.session_at(now), self.rng)
        if due is not None:
            return due
        finder = getattr(self.calendar, "next_session_change", None)
        if finder is None:
            return now + _IDLE_RECHECK
        try:
            nxt: datetime = finder(now)
        except LookupError:
            return now + _IDLE_RECHECK
        return nxt

    async def tick(self, now: datetime) -> list[PriceQuote]:
        return await self.read(now) if self.due_now(now) else []

    async def read(self, now: datetime, *, cross_check: bool = False) -> list[PriceQuote]:
        """One poll whatever the hour."""
        self.polls += 1
        quotes = await self.service.poll(self.tickers, cross_check=cross_check)
        ticks = []
        for q in quotes:
            if self._last_tick.get(q.ticker) == q.observed_at:
                continue
            self._last_tick[q.ticker] = q.observed_at
            ticks.append(
                PriceTick(
                    ts=q.observed_at,
                    symbol=q.ticker,
                    source=q.source,
                    price=q.price,
                    session=q.session,
                )
            )
        try:
            if ticks:
                await self.store.add_ticks(ticks)
            for view in self.service.book.latest_views(now):
                await self.store.set_latest(view)
        except Exception as exc:
            log.warning("price.store_failed", error=type(exc).__name__, detail=str(exc))
        return quotes

    async def run(self, clock: Clock, *, max_runs: int | None = None) -> int:
        """Poll forever on the cadence (the engine supervises this task, P8a)."""

        async def job() -> None:
            await self.tick(clock.now())

        return await run_periodic(
            clock, job, self.cadence, self.calendar, rng=self.rng, max_runs=max_runs
        )
