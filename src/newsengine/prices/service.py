"""PriceService: one poll through the failover chain, cross-checked against a second source
(ARCH 3.1, 6, 8) [D-02, D-05, O-26, O-39].

``poll(tickers)``:

1. ``chain.call(get_quotes, QUOTE)`` gives the quotes from the first healthy provider
   (breakers, quotas, sticky fallback and stale failover live in the chain).
2. Inside that call, a provider whose timestamp for a ticker has not moved for
   ``frozen_polls`` polls while another provider has newer data is :class:`StaleData`, so the
   chain moves on (research 08 row 11) [O-26].
3. Every ``cross_check_every`` polls a second fresh source is asked
   (``fan_in(..., exclude={primary})``). Its previous close is offered to the book as a
   reference candidate (Alpaca's is dated) and its ``move_day`` is compared with the primary's:
   a gap over ``disagreement_pp`` marks the ticker ``confidence="low"`` [O-26].
4. Quotes go into the :class:`PriceBook`. If every provider fails, nothing is written: the book
   keeps the last price and its freshness decays to STALE / DEAD, never blank (D-02).
5. A ticker without a price or a confirmed close also takes them from answers that were
   refused only for being old: on a first start before the US opens every free source may be
   old, and its dated close is what the day is measured from [O-39, O-84].

``reconcile_prev_close(tickers)`` runs once a day: it compares the previous close of two
sources and the pinned reference; a gap over 0.5% is a warning event and flags the day.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import PriceQuote, Session
from newsengine.prices.book import PriceBook, pct
from newsengine.providers.base import Capability, PriceProvider
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import AllProvidersFailed, Offline, StaleData

log = get_logger(__name__)

EventSink = Callable[[str, dict[str, Any]], None]


@dataclass
class _Seen:
    observed_at: datetime
    count: int


@dataclass(frozen=True)
class PrevCloseCheck:
    ticker: str
    values: dict[str, float]  # source -> previous close (the pinned ref as "pinned:<src>")
    gap_pct: float
    mismatch: bool


class PriceService:
    def __init__(
        self,
        chain: FailoverChain[Any],
        clock: Clock,
        book: PriceBook,
        *,
        cross_check_every: int = 5,
        frozen_polls: int = 5,
        disagreement_pp: float | None = None,
        prev_close_tolerance_pct: float = 0.5,
        on_event: EventSink | None = None,
    ) -> None:
        self.chain = chain
        self.clock = clock
        self.book = book
        self.cross_check_every = cross_check_every
        self.frozen_polls = frozen_polls
        self.disagreement_pp = book.disagreement_pp if disagreement_pp is None else disagreement_pp
        self.prev_close_tolerance_pct = prev_close_tolerance_pct
        self.on_event = on_event
        self.polls = 0
        self.last_provider: str | None = None
        self.last_error: Exception | None = None
        self._seen: dict[tuple[str, str], _Seen] = {}
        self._newest: dict[str, dict[str, datetime]] = {}  # ticker -> provider -> newest t

    # ------------------------------------------------------------ frozen detection
    def _track(self, provider: str, quotes: Sequence[PriceQuote]) -> list[str]:
        """Count polls with an unchanged provider timestamp; return tickers that look frozen."""
        frozen = []
        for q in quotes:
            key = (provider, q.ticker)
            seen = self._seen.get(key)
            if seen is not None and seen.observed_at == q.observed_at:
                seen.count += 1
            else:
                self._seen[key] = seen = _Seen(q.observed_at, 1)
            newest = self._newest.setdefault(q.ticker, {})
            if provider not in newest or q.observed_at > newest[provider]:
                newest[provider] = q.observed_at
            others = [t for name, t in newest.items() if name != provider]
            if seen.count >= self.frozen_polls and any(t > q.observed_at for t in others):
                frozen.append(q.ticker)
        return frozen

    def _op(self, tickers: Sequence[str]) -> Callable[[PriceProvider], Any]:
        async def op(p: PriceProvider) -> list[PriceQuote]:
            quotes = await p.get_quotes(tickers)
            frozen = self._track(p.name, quotes)
            if frozen:
                raise StaleData(
                    f"{p.name}: timestamp unchanged for {self.frozen_polls} polls while another "
                    f"source moved ({','.join(frozen)})",
                    data=quotes,
                    provider=p.name,
                )
            return quotes

        return op

    def _emit(self, kind: str, **payload: Any) -> None:
        if self.on_event is not None:
            self.on_event(kind, payload)

    def _use_stale(self, tickers: Sequence[str]) -> None:
        now = self.clock.now()
        missing = {t for t in tickers if not self.book.settled(t, now)}
        for _, exc in self.chain.last_results if missing else []:
            for q in (exc.data or []) if isinstance(exc, StaleData) else []:
                if q.ticker in missing:
                    self.book.offer_stale(q)

    # ------------------------------------------------------------ poll
    async def poll(self, tickers: Sequence[str], *, cross_check: bool = False) -> list[PriceQuote]:
        self.polls += 1
        op = self._op(tickers)
        try:
            quotes, provider = await self.chain.call(op, Capability.QUOTE)
        except (AllProvidersFailed, Offline) as exc:
            self.last_error = exc
            self._use_stale(tickers)
            log.warning("price.poll_failed", error=type(exc).__name__, detail=str(exc))
            self._emit("price_poll_failed", error=type(exc).__name__)
            return []
        self.last_error = None
        if provider != self.last_provider:
            if self.last_provider is not None:
                log.info("price.provider_changed", old=self.last_provider, new=provider)
                self._emit("price_provider_changed", old=self.last_provider, new=provider)
            self.last_provider = provider
        self._use_stale(tickers)
        for q in quotes:
            self.book.update(q)
        due = self.cross_check_every > 0 and (self.polls - 1) % self.cross_check_every == 0
        if due or cross_check:
            await self._cross_check(tickers, quotes, provider)
        return list(quotes)

    async def _cross_check(
        self, tickers: Sequence[str], main: Sequence[PriceQuote], provider: str
    ) -> None:
        try:
            answers = await self.chain.fan_in(
                self._op(tickers), Capability.QUOTE, n=1, exclude={provider}
            )
        except (AllProvidersFailed, Offline) as exc:
            self._use_stale(tickers)
            log.info("price.cross_check_skipped", error=type(exc).__name__)
            return
        self._use_stale(tickers)
        other_quotes, other = answers[0]
        by_ticker = {q.ticker: q for q in other_quotes}
        for q in main:
            o = by_ticker.get(q.ticker)
            if o is None:
                continue
            self.book.observe_reference(o)
            if self.book.calendar.session_at(q.fetched_at) is Session.CLOSED:
                continue  # last prints of different moments: nothing to compare
            ref = self.book.state(q.ticker, q.fetched_at).ref_price
            m1 = pct(q.price, ref if ref else (q.prev_close or q.price))
            m2 = pct(o.price, ref if ref else (o.prev_close or o.price))
            gap = abs(m1 - m2)
            disagree = gap > self.disagreement_pp
            self.book.set_disagreement(q.ticker, disagree)
            if disagree:
                log.warning(
                    "price.disagreement",
                    ticker=q.ticker,
                    primary=provider,
                    primary_move=round(m1, 3),
                    secondary=other,
                    secondary_move=round(m2, 3),
                    gap_pp=round(gap, 3),
                )
                self._emit(
                    "price_disagreement",
                    ticker=q.ticker,
                    sources=[provider, other],
                    gap_pp=round(gap, 3),
                )

    # ------------------------------------------------------------ daily reconcile
    async def reconcile_prev_close(self, tickers: Sequence[str]) -> list[PrevCloseCheck]:
        """Compare previous closes across two sources and the pinned reference [O-20, O-39]."""
        try:
            answers = await self.chain.fan_in(self._op(tickers), Capability.QUOTE, n=2)
        except (AllProvidersFailed, Offline) as exc:
            log.warning("price.reconcile_failed", error=type(exc).__name__)
            return []
        values: dict[str, dict[str, float]] = {t: {} for t in tickers}
        for quotes, provider in answers:
            for q in quotes:
                if q.prev_close is not None and q.ticker in values:
                    values[q.ticker][provider] = q.prev_close
        out = []
        now = self.clock.now()
        for ticker in tickers:
            vals = dict(values[ticker])
            state = self.book.state(ticker, now)
            if state.ref_price is not None:
                vals[f"pinned:{state.ref_source}"] = state.ref_price
            if len(vals) < 2:
                continue
            lo, hi = min(vals.values()), max(vals.values())
            gap = pct(hi, lo)
            mismatch = gap > self.prev_close_tolerance_pct
            out.append(PrevCloseCheck(ticker, vals, gap, mismatch))
            if mismatch:
                self.book.flag_ref_mismatch(ticker)
                log.warning("price.prev_close_mismatch", ticker=ticker, values=vals, gap_pct=gap)
                self._emit("prev_close_mismatch", ticker=ticker, values=vals, gap_pct=round(gap, 3))
        return out
