"""PriceBook: latest price, pinned session reference close, move_day, price history, confirm
counters and freshness per ticker (ARCH 7.2 and 8) [D-02, D-06, D-16, O-24, O-26, O-35, O-39].

The reference close (O-39) is pinned once per ``session_day`` (the NY day that starts at
04:00 ET) and never changed by a failover:

1. A provider close counts only if it is dated and its date equals the date of
   ``calendar.previous_regular_close`` for that session day (Alpaca ``prevDailyBar.t``, or a
   dated 1d bar). The first such close fixes the reference.
2. Otherwise our own last regular-session tick for that date (within 5 min of the close), a
   provider's dated daily close (``PriceQuote.day_close``), or a 1d bar seeded from the store
   or snapshot (``seed_close``), fixes it.
3. With nothing dated, an undated close (Finnhub ``pc``, yfinance
   ``regularMarketPreviousClose``) is used as a *provisional* reference: ``confidence="low"``
   and replaced as soon as a dated close arrives. That is the only mid-day replacement. The
   undated close of a quote from an earlier day is the close before last, and is ignored.
4. A dated close from another source (or our own close) that differs by more than
   ``disagreement_pp`` percent is logged and marks the day ``confidence="low"``. The pinned
   value stays.

``move_day`` = (price - ref) / ref * 100, extended hours included. After today's regular close
(POST, and the quiet hours up to the 04:00 ET day boundary) the reference is TODAY's regular
close, our own last regular print (``reference_type="session_close"``), so a stock up 3% in the
day that drops 5% after earnings shows about -5% and climbs its own ladder [O-76]. Pre-market
keeps the previous close. ``prev_close_price``/``move_prev_close`` always carry the previous
close and the move against it. Without our own close for today the previous close stays (logged
once per day). A ladder level is
*confirmed* after ``confirm_polls`` consecutive polls past it; in PRE/POST those polls must
also span at least 3 minutes (thin liquidity, research 08 row 10). ``price_at``/``move_since``
serve the early bar (O-35) from a 72 h history.

The book never reads the wall clock: time comes from each quote's ``fetched_at`` or from the
``now`` passed to :meth:`state` (an optional injected Clock is the fallback).
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from newsengine.clock import Clock
from newsengine.config import Settings
from newsengine.logging import get_logger
from newsengine.market.calendar import SESSION_DAY_START, MarketCalendar, ny_datetime
from newsengine.market.sessions import is_extended
from newsengine.models import (
    BarRes,
    Confidence,
    Freshness,
    LatestPrice,
    PriceBar,
    PriceQuote,
    ReferenceType,
    Session,
    ny_date,
)

log = get_logger(__name__)

OWN_SOURCE = "own"
HISTORY = timedelta(hours=72)
OWN_CLOSE_WINDOW = timedelta(minutes=5)  # a regular tick this close to the bell is "the close"
EXTENDED_CONFIRM_SPAN = timedelta(minutes=3)
REGULAR_DEAD_AFTER_S = 600.0  # 10 min
EXTENDED_DEAD_AFTER_S = 1800.0  # 30 min
_OWN_CLOSES_KEPT = 10
SNAPSHOT_VERSION = 1


@dataclass(frozen=True)
class RefCandidate:
    """A previous-close value on offer. ``close_date`` None means the provider did not date it."""

    price: float
    source: str
    close_date: date | None = None


@dataclass(frozen=True)
class PinnedRef:
    price: float
    time: datetime  # the regular close the reference belongs to
    source: str
    provisional: bool
    session_day: date


@dataclass(frozen=True)
class PriceState:
    ticker: str
    price: float | None
    observed_at: datetime | None
    provider: str | None
    ref_price: float | None
    ref_time: datetime | None
    ref_source: str | None
    ref_provisional: bool
    reference_type: ReferenceType
    move_day: float | None
    high_water: float
    confirmed_levels: tuple[float, ...]
    session: Session
    session_day: date
    extended: bool
    confidence: Confidence
    freshness: Freshness
    age_s: float | None
    disagreement: bool
    ref_mismatch: bool
    # the previous regular close and the move against it, whatever ``reference_type`` [O-76]
    prev_close_price: float | None = None
    move_prev_close: float | None = None


@dataclass
class _Streak:
    count: int
    first_at: datetime
    sign: int


@dataclass
class _Ticker:
    last: PriceQuote | None = None
    times: list[datetime] = field(default_factory=list)
    prices: list[float] = field(default_factory=list)
    ref: PinnedRef | None = None
    day: date | None = None
    streaks: dict[float, _Streak] = field(default_factory=dict)
    confirmed: set[float] = field(default_factory=set)
    high_water: float = 0.0
    disagreement: bool = False
    ref_mismatch: bool = False
    own_closes: dict[date, tuple[float, datetime, str]] = field(default_factory=dict)
    ref_kind: ReferenceType | None = None  # what the confirm counters are measured against
    no_close_warned: date | None = None


def pct(price: float, ref: float) -> float:
    return (price - ref) / ref * 100.0


class PriceBook:
    def __init__(
        self, calendar: MarketCalendar, cfg: Settings, *, clock: Clock | None = None
    ) -> None:
        self.calendar = calendar
        self.clock = clock
        self.ladder: tuple[float, ...] = tuple(sorted(cfg.price.ladder))
        self.confirm_polls = max(1, cfg.price.confirm_polls)
        self.disagreement_pp = cfg.price.disagreement_pp
        self.regular_interval_s = float(cfg.providers.price.regular_interval_s)
        self.extended_interval_s = float(cfg.providers.price.extended_interval_s)
        # providers that are asked less often than the poll loop runs [O-20]
        self.provider_interval_s = {"yfinance": float(cfg.providers.price.yfinance_interval_s)}
        self._cfg = cfg
        self._t: dict[str, _Ticker] = {}

    # ------------------------------------------------------------ helpers
    def _get(self, ticker: str) -> _Ticker:
        return self._t.setdefault(ticker.upper(), _Ticker())

    @property
    def tickers(self) -> list[str]:
        return sorted(self._t)

    def expected_close(self, session_day: date) -> datetime:
        """The regular close the reference for ``session_day`` must come from."""
        return self.calendar.previous_regular_close(ny_datetime(session_day, SESSION_DAY_START))

    def _roll_day(self, st: _Ticker, day: date) -> None:
        """Ladders, confirm counters and day flags reset at 04:00 ET (ARCH 8 daily reset)."""
        if st.day == day:
            return
        st.day = day
        st.streaks.clear()
        st.confirmed.clear()
        st.high_water = 0.0
        st.disagreement = False
        st.ref_mismatch = False

    def _note_own_close(self, st: _Ticker, q: PriceQuote) -> None:
        """Our own close = the last print stamped inside the 5 min before the regular close,
        judged by the provider timestamp, so the official 16:00 print fetched a minute after
        the bell (session POST at fetch time) counts too [review #16 item 7]."""
        d = ny_date(q.observed_at)
        hours = self.calendar.regular_hours(d)
        if hours is None:
            return
        _, close = hours
        if not (close - OWN_CLOSE_WINDOW <= q.observed_at <= close):
            return
        prev = st.own_closes.get(d)
        if prev is None or q.observed_at >= prev[1]:
            st.own_closes[d] = (q.price, q.observed_at, OWN_SOURCE)
            for old in sorted(st.own_closes)[:-_OWN_CLOSES_KEPT]:
                del st.own_closes[old]

    def _note_day_close(self, st: _Ticker, q: PriceQuote) -> None:
        """A provider's dated daily close, once that session is over. A print of our own near
        the bell is better and replaces it."""
        d = q.day_close_date
        if q.day_close is None or d is None or d in st.own_closes:
            return
        hours = self.calendar.regular_hours(d)
        if hours is None or q.fetched_at <= hours[1]:
            return
        st.own_closes[d] = (q.day_close, hours[1] - OWN_CLOSE_WINDOW, q.source)
        for old in sorted(st.own_closes)[:-_OWN_CLOSES_KEPT]:
            del st.own_closes[old]

    def _keep_close(
        self, st: _Ticker, d: date, price: float, source: str, *, replace: bool = False
    ) -> None:
        """Remember the close of a day that is no longer the reference, for ``day_ref``."""
        hours = self.calendar.regular_hours(d)
        if hours is None or (d in st.own_closes and not replace):
            return
        st.own_closes[d] = (price, hours[1] - OWN_CLOSE_WINDOW, source)
        for old in sorted(st.own_closes)[:-_OWN_CLOSES_KEPT]:
            del st.own_closes[old]

    def seed_close(
        self, ticker: str, close_date: date, price: float, source: str = OWN_SOURCE
    ) -> None:
        """A regular-session close we already hold for ``close_date`` (snapshot, or a provider
        1d bar via :meth:`seed_close_bar`). Never feed it a 1d bar from ``prices.rollup``: its
        ``c`` is the last tick of the whole day, after-hours included."""
        hours = self.calendar.regular_hours(close_date)
        if hours is None:
            raise ValueError(f"{close_date} is not a trading day")
        self._get(ticker).own_closes[close_date] = (price, hours[1], source)

    def seed_close_bar(self, bar: PriceBar) -> None:
        """Seed from a provider daily bar. Only ``res=1d`` bars marked ``session=REGULAR``
        are accepted; rollup 1d bars always carry ``session=None`` and are refused, so an
        after-hours tick can never become the reference close [review #16 item 8]."""
        if bar.res is not BarRes.D1 or bar.session is not Session.REGULAR:
            raise ValueError(
                f"only regular-session 1d provider bars can seed a close, got "
                f"{bar.res.value}/{bar.session}"
            )
        self.seed_close(bar.symbol, ny_date(bar.t), bar.c, source=f"bar:{bar.symbol}")

    # ------------------------------------------------------------ reference close [O-39]
    def pin_reference(
        self, ticker: str, session_day: date, candidates: Iterable[RefCandidate]
    ) -> PinnedRef | None:
        """Pin (or keep) the reference close for ``session_day`` (ARCH 7.2 steps 1 to 4)."""
        st = self._get(ticker)
        cands = list(candidates)
        close_t = self.expected_close(session_day)
        close_d = ny_date(close_t)
        current = st.ref if st.ref is not None and st.ref.session_day == session_day else None

        dated = [c for c in cands if c.close_date == close_d]
        own: RefCandidate | None = None
        if close_d in st.own_closes:
            price, _, source = st.own_closes[close_d]
            own = RefCandidate(price, source, close_d)
        checks = dated + ([own] if own is not None else [])
        for c in cands:
            if c.close_date is not None and c.close_date != close_d:
                if c.close_date < close_d:  # what a price of that earlier day is shown against
                    self._keep_close(st, c.close_date, c.price, c.source)
                log.info(
                    "price.ref_wrong_date",
                    ticker=ticker,
                    source=c.source,
                    got=c.close_date.isoformat(),
                    want=close_d.isoformat(),
                )
        if current is not None and not current.provisional:
            self._cross_check(st, ticker, current, checks)
            return current

        chosen: RefCandidate | None = dated[0] if dated else own
        if chosen is not None:
            pinned = PinnedRef(chosen.price, close_t, chosen.source, False, session_day)
            if current is not None:
                log.info(
                    "price.ref_confirmed",
                    ticker=ticker,
                    provisional=current.price,
                    dated=pinned.price,
                    source=pinned.source,
                )
            self._set_ref(st, pinned)
            log.info(
                "price.ref_pinned",
                ticker=ticker,
                session_day=session_day.isoformat(),
                ref=pinned.price,
                source=pinned.source,
            )
            self._cross_check(st, ticker, pinned, checks)
            return pinned
        if current is not None:
            return current
        undated = [c for c in cands if c.close_date is None]
        if not undated:
            return None
        c = undated[0]
        self._set_ref(st, PinnedRef(c.price, close_t, c.source, True, session_day))
        log.warning(
            "price.ref_provisional",
            ticker=ticker,
            session_day=session_day.isoformat(),
            ref=c.price,
            source=c.source,
        )
        return st.ref

    def _set_ref(self, st: _Ticker, ref: PinnedRef) -> None:
        """A new reference invalidates everything measured against the old one: confirm
        counters and confirmed levels restart, and the high-water move is recomputed from
        the current price only [review #16 item 2, O-39, O-50]."""
        if st.ref == ref:
            return
        old = st.ref
        if old is not None and old.time < ref.time and not old.provisional:
            self._keep_close(st, ny_date(old.time), old.price, old.source, replace=True)
        st.ref = ref
        st.streaks.clear()
        st.confirmed.clear()
        st.high_water = 0.0 if st.last is None else pct(st.last.price, ref.price)

    def _cross_check(
        self, st: _Ticker, ticker: str, pinned: PinnedRef, dated: Sequence[RefCandidate]
    ) -> None:
        for c in dated:
            if c.source == pinned.source:
                continue
            gap = abs(pct(c.price, pinned.price))
            if gap > self.disagreement_pp:
                if not st.ref_mismatch:
                    log.warning(
                        "price.ref_mismatch",
                        ticker=ticker,
                        pinned=pinned.price,
                        pinned_source=pinned.source,
                        other=c.price,
                        other_source=c.source,
                        gap_pct=round(gap, 3),
                    )
                st.ref_mismatch = True

    def candidates_from(self, quote: PriceQuote) -> list[RefCandidate]:
        if quote.prev_close is None:
            return []
        # "the previous close" of data from an earlier day is the close before last
        data_day = quote.day_close_date or ny_date(quote.observed_at)
        today = self.calendar.session_day(quote.fetched_at)
        if quote.prev_close_date is None and data_day < today:
            return []
        return [RefCandidate(quote.prev_close, quote.source, quote.prev_close_date)]

    def observe_reference(self, quote: PriceQuote) -> PinnedRef | None:
        """Offer a quote's previous close (e.g. from a cross-check source) without using its
        price."""
        st = self._get(quote.ticker)
        day = self.calendar.session_day(quote.fetched_at)
        self._roll_day(st, day)
        self._note_day_close(st, quote)
        return self.pin_reference(quote.ticker, day, self.candidates_from(quote))

    def settled(self, ticker: str, now: datetime) -> bool:
        """A price, and a confirmed close to measure it from."""
        ref = self.current_ref(ticker, now)
        return self._get(ticker).last is not None and ref is not None and not ref.provisional

    def offer_stale(self, quote: PriceQuote) -> None:
        """A quote that is too old to be today's price. Its closes are good, and a newer price
        than the one we have (or the first) is worth showing as an old one [O-84]. It never
        counts as a confirm poll."""
        st = self._get(quote.ticker)
        self._roll_day(st, self.calendar.session_day(quote.fetched_at))
        if st.last is None or quote.observed_at > st.last.observed_at:
            st.last = quote
            self._remember(st, quote.observed_at, quote.price)
        self._note_own_close(st, quote)
        self.observe_reference(quote)

    # ------------------------------------------------------------ updates
    def restore_latest(self, latest: LatestPrice, now: datetime) -> None:
        """Advance an older snapshot without counting a recovery read as a confirm poll."""
        st = self._get(latest.symbol)
        if st.last is not None and st.last.observed_at >= latest.as_of:
            return
        day = self.calendar.session_day(now)
        self._roll_day(st, day)
        st.last = PriceQuote(
            ticker=latest.symbol,
            source=latest.source,
            price=latest.price,
            observed_at=latest.as_of,
            fetched_at=now,
            session=latest.session,
            is_extended=latest.extended,
        )
        self._remember(st, latest.as_of, latest.price)
        self._note_own_close(st, st.last)
        if latest.prev_close is not None and latest.prev_close_time == self.expected_close(day):
            self._set_ref(
                st,
                PinnedRef(
                    latest.prev_close,
                    latest.prev_close_time,
                    latest.ref_source or latest.source,
                    latest.ref_provisional,
                    day,
                ),
            )

    def update(self, quote: PriceQuote) -> PriceState:
        st = self._get(quote.ticker)
        now = quote.fetched_at
        day = self.calendar.session_day(now)
        self._roll_day(st, day)
        self._note_own_close(st, quote)
        self._note_day_close(st, quote)
        # only a newer provider timestamp is a new observation: a repeated (frozen) or older
        # quote never counts as a confirm poll [review #16 item 4]
        newer = st.last is None or quote.observed_at > st.last.observed_at
        if newer or (st.last is not None and quote.observed_at == st.last.observed_at):
            st.last = quote
            self._remember(st, quote.observed_at, quote.price)
        prev = self.pin_reference(quote.ticker, day, self.candidates_from(quote))
        ref, kind = self._effective(st, quote.ticker, now, prev)
        if ref is not None and st.ref_kind is not None and kind is not st.ref_kind:
            # the reference moved to today's close (or back): every count restarts [O-76]
            st.streaks.clear()
            st.confirmed.clear()
            st.high_water = 0.0
        if ref is not None:
            st.ref_kind = kind
        if ref is not None and st.last is not None and newer:
            extended = is_extended(self.calendar.session_at(now))
            self._confirm(st, pct(st.last.price, ref.price), quote.observed_at, extended)
        return self.state(quote.ticker, now)

    def session_close(self, ticker: str, now: datetime) -> PinnedRef | None:
        """Today's regular close (our own last regular print) once ``now`` is past it, on the
        same session day; None before the close or when we have no print near the bell."""
        st = self._get(ticker)
        day = self.calendar.session_day(now)
        hours = self.calendar.regular_hours(day)
        if hours is None or now <= hours[1]:  # the closing print itself is regular
            return None
        own = st.own_closes.get(day)
        if own is None:
            if st.no_close_warned != day:
                st.no_close_warned = day
                log.warning(
                    "price.no_session_close",
                    ticker=ticker.upper(),
                    session_day=day.isoformat(),
                    note="after-hours moves stay measured from the previous close",
                )
            return None
        price, _, source = own
        return PinnedRef(price, hours[1], source, False, day)

    def _effective(
        self, st: _Ticker, ticker: str, now: datetime, prev: PinnedRef | None
    ) -> tuple[PinnedRef | None, ReferenceType]:
        """The reference moves are measured against at ``now`` [O-24, O-76]."""
        today = self.session_close(ticker, now)
        if today is not None:
            return today, ReferenceType.SESSION_CLOSE
        return prev, ReferenceType.PREV_REGULAR_CLOSE

    def _remember(self, st: _Ticker, t: datetime, price: float) -> None:
        if st.times and t <= st.times[-1]:
            if t == st.times[-1]:
                st.prices[-1] = price
            return
        st.times.append(t)
        st.prices.append(price)
        cut = bisect.bisect_left(st.times, t - HISTORY)
        if cut:
            del st.times[:cut]
            del st.prices[:cut]

    def _confirm(self, st: _Ticker, move: float, t: datetime, extended: bool) -> None:
        """``t`` is the provider timestamp: the PRE/POST 3-minute span is measured on it."""
        now = t
        if abs(move) > abs(st.high_water):
            st.high_water = move
        sign = 1 if move >= 0 else -1
        for level in self.ladder:
            if abs(move) < level:
                st.streaks.pop(level, None)
                st.confirmed.discard(level)
                continue
            streak = st.streaks.get(level)
            if streak is None or streak.sign != sign:
                streak = _Streak(0, now, sign)
                st.confirmed.discard(level)
            streak.count += 1
            st.streaks[level] = streak
            enough = streak.count >= self.confirm_polls
            if enough and extended:
                enough = now - streak.first_at >= EXTENDED_CONFIRM_SPAN
            if enough:
                st.confirmed.add(level)

    def set_disagreement(self, ticker: str, flag: bool) -> None:
        """Set by the PriceService cross-check: a second fresh source differs on move_day by
        more than ``disagreement_pp`` [O-26]."""
        self._get(ticker).disagreement = flag

    def flag_ref_mismatch(self, ticker: str) -> None:
        self._get(ticker).ref_mismatch = True

    # ------------------------------------------------------------ reads
    def _now(self, now: datetime | None, st: _Ticker | None = None) -> datetime:
        if now is not None:
            return now
        if self.clock is not None:
            return self.clock.now()
        if st is not None and st.last is not None:
            return st.last.fetched_at
        raise ValueError("PriceBook needs 'now' (no clock and no quote yet)")

    def freshness(
        self, session: Session, age_s: float | None, provider: str | None = None
    ) -> Freshness:
        """REGULAR: FRESH < 2 x poll interval, STALE < 10 min, else DEAD. PRE/POST: FRESH
        < 2 x interval, STALE < 30 min. CLOSED: the last close is always FRESH (ARCH 8).
        The interval is that of ``provider``, the source of the price: Yahoo is asked every
        5 min, so its price is not old after 2."""
        if session is Session.CLOSED:
            return Freshness.FRESH
        if age_s is None:
            return Freshness.DEAD
        if session is Session.REGULAR:
            fresh, dead = 2 * self.regular_interval_s, REGULAR_DEAD_AFTER_S
        else:
            fresh, dead = 2 * self.extended_interval_s, EXTENDED_DEAD_AFTER_S
        fresh = min(dead, max(fresh, 2 * self.provider_interval_s.get(provider or "", 0.0)))
        if age_s < fresh:
            return Freshness.FRESH
        if age_s < dead:
            return Freshness.STALE
        return Freshness.DEAD

    def current_ref(self, ticker: str, now: datetime) -> PinnedRef | None:
        """The pin for ``now``'s session day, or None. A previous day's pin is never used for
        a later day [review #16 item 1, O-39, O-50]: at 04:00 ET before the first poll, or
        when the day's first quotes bring nothing usable, there is no reference (move_day
        None, confidence low) until our own close or a dated close pins it."""
        st = self._get(ticker)
        day = self.calendar.session_day(now)
        if st.ref is not None and st.ref.session_day == day:
            return st.ref
        if st.day is None or day > st.day:  # moving forward: try our own close for that day
            self._roll_day(st, day)
            return self.pin_reference(ticker, day, [])
        return None

    def day_ref(self, ticker: str, now: datetime) -> PinnedRef | None:
        """The previous close as the page needs it: of the day the latest price is from. On a
        weekend, and at 04:00 ET before the first trade, that is an earlier day, and against
        its own close every stock would read 0.0%. Never used for an alert."""
        today = self.current_ref(ticker, now)
        st = self._get(ticker)
        if st.last is None:
            return today
        day = self.calendar.session_day(st.last.observed_at)
        if day >= self.calendar.session_day(now):
            return today
        if st.ref is not None and st.ref.session_day == day:
            return st.ref
        close_t = self.expected_close(day)
        kept = st.own_closes.get(ny_date(close_t))
        return None if kept is None else PinnedRef(kept[0], close_t, kept[2], False, day)

    def state(self, ticker: str, now: datetime | None = None) -> PriceState:
        st = self._get(ticker)
        now = self._now(now, st)
        session = self.calendar.session_at(now)
        extended = is_extended(session)
        last = st.last
        prev = self.current_ref(ticker, now)
        ref, kind = self._effective(st, ticker, now, prev)
        age = None if last is None else max(0.0, (now - last.observed_at).total_seconds())
        move = None if last is None or ref is None else pct(last.price, ref.price)
        move_prev = None if last is None or prev is None else pct(last.price, prev.price)
        low = (
            extended
            or (ref is not None and ref.provisional)
            or st.disagreement
            or st.ref_mismatch
            or ref is None
        )
        return PriceState(
            ticker=ticker.upper(),
            price=None if last is None else last.price,
            observed_at=None if last is None else last.observed_at,
            provider=None if last is None else last.source,
            ref_price=None if ref is None else ref.price,
            ref_time=None if ref is None else ref.time,
            ref_source=None if ref is None else ref.source,
            ref_provisional=bool(ref and ref.provisional),
            reference_type=kind,
            move_day=move,
            high_water=st.high_water,
            confirmed_levels=tuple(sorted(st.confirmed)),
            session=session,
            session_day=self.calendar.session_day(now),
            extended=extended,
            confidence=Confidence.LOW if low else Confidence.HIGH,
            freshness=self.freshness(session, age, None if last is None else last.source),
            age_s=age,
            disagreement=st.disagreement,
            ref_mismatch=st.ref_mismatch,
            prev_close_price=None if prev is None else prev.price,
            move_prev_close=move_prev,
        )

    def price_at(self, ticker: str, t: datetime) -> float | None:
        """Last price at or before ``t`` (history kept 72 h) [O-35]."""
        st = self._get(ticker)
        i = bisect.bisect_right(st.times, t)
        return st.prices[i - 1] if i else None

    def history(
        self, ticker: str, since: datetime | None = None, *, limit: int
    ) -> list[tuple[datetime, float]]:
        """(provider time, price) at or after ``since``, oldest first, at most the newest
        ``limit`` (72 h are kept). Read only: an unknown ticker is empty, not created."""
        st = self._t.get(ticker.upper())
        if st is None:
            return []
        lo = 0 if since is None else bisect.bisect_left(st.times, since)
        lo = max(lo, len(st.times) - limit)
        return list(zip(st.times[lo:], st.prices[lo:], strict=True))

    def move_since(self, ticker: str, t: datetime, window_min: float = 60) -> float:
        """Largest move (signed, by absolute size) vs ``price_at(t)`` over the ``window_min``
        after ``t``. 0.0 when there is no price at ``t``. Drives the 1.5% early bar [O-35]."""
        st = self._get(ticker)
        base = self.price_at(ticker, t)
        if base is None:
            return 0.0
        lo = bisect.bisect_right(st.times, t)
        hi = bisect.bisect_right(st.times, t + timedelta(minutes=window_min))
        best = 0.0
        for p in st.prices[lo:hi]:
            m = pct(p, base)
            if abs(m) > abs(best):
                best = m
        return best

    def latest_view(self, ticker: str, now: datetime | None = None) -> LatestPrice | None:
        """The API view keeps the day move against the previous close at every hour, and a price
        of an earlier day keeps the move of that day; alerts after the close use today's close
        (``state``) [O-76]."""
        st = self._get(ticker)
        if st.last is None:
            return None
        s = self.state(ticker, now)
        prev = self.day_ref(ticker, self._now(now, st))
        assert s.price is not None and s.observed_at is not None and s.provider is not None
        return LatestPrice(
            symbol=s.ticker,
            price=s.price,
            as_of=s.observed_at,
            source=s.provider,
            prev_close=None if prev is None else prev.price,
            prev_close_time=None if prev is None else prev.time,
            ref_source=None if prev is None else prev.source,
            ref_provisional=bool(prev and prev.provisional),
            move_day_pct=None if prev is None else pct(s.price, prev.price),
            session=s.session,
            extended=s.extended,
            stale=s.freshness is not Freshness.FRESH,
            freshness=s.freshness,
            age_s=s.age_s or 0.0,
            confidence=s.confidence,
        )

    def latest_views(self, now: datetime | None = None) -> list[LatestPrice]:
        views = (self.latest_view(t, now) for t in self.tickers)
        return [v for v in views if v is not None]

    # ------------------------------------------------------------ snapshot
    def to_snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for sym, st in self._t.items():
            out[sym] = {
                "last": None if st.last is None else st.last.model_dump(mode="json"),
                "history": [[t.isoformat(), p] for t, p in zip(st.times, st.prices, strict=True)],
                "ref": None
                if st.ref is None
                else {
                    "price": st.ref.price,
                    "time": st.ref.time.isoformat(),
                    "source": st.ref.source,
                    "provisional": st.ref.provisional,
                    "session_day": st.ref.session_day.isoformat(),
                },
                "day": None if st.day is None else st.day.isoformat(),
                "streaks": [
                    [lvl, s.count, s.first_at.isoformat(), s.sign] for lvl, s in st.streaks.items()
                ],
                "confirmed": sorted(st.confirmed),
                "high_water": st.high_water,
                "disagreement": st.disagreement,
                "ref_mismatch": st.ref_mismatch,
                "ref_kind": None if st.ref_kind is None else st.ref_kind.value,
                "own_closes": [
                    [d.isoformat(), p, t.isoformat(), src]
                    for d, (p, t, src) in sorted(st.own_closes.items())
                ],
            }
        return {"version": SNAPSHOT_VERSION, "tickers": out}

    @classmethod
    def from_snapshot(
        cls,
        data: dict[str, Any],
        calendar: MarketCalendar,
        cfg: Settings,
        *,
        clock: Clock | None = None,
    ) -> PriceBook:
        book = cls(calendar, cfg, clock=clock)
        if data.get("version") != SNAPSHOT_VERSION:
            log.warning("price.snapshot_version", got=data.get("version"))
            return book
        for sym, raw in (data.get("tickers") or {}).items():
            st = book._get(sym)
            if raw.get("last"):
                st.last = PriceQuote.model_validate(raw["last"])
            for t, p in raw.get("history") or []:
                st.times.append(datetime.fromisoformat(t))
                st.prices.append(float(p))
            if raw.get("ref"):
                r = raw["ref"]
                st.ref = PinnedRef(
                    float(r["price"]),
                    datetime.fromisoformat(r["time"]),
                    str(r["source"]),
                    bool(r["provisional"]),
                    date.fromisoformat(r["session_day"]),
                )
            st.day = date.fromisoformat(raw["day"]) if raw.get("day") else None
            for lvl, count, first, sign in raw.get("streaks") or []:
                st.streaks[float(lvl)] = _Streak(int(count), datetime.fromisoformat(first), sign)
            st.confirmed = {float(x) for x in raw.get("confirmed") or []}
            st.high_water = float(raw.get("high_water") or 0.0)
            st.disagreement = bool(raw.get("disagreement"))
            st.ref_mismatch = bool(raw.get("ref_mismatch"))
            if raw.get("ref_kind"):
                st.ref_kind = ReferenceType(raw["ref_kind"])
            for d, p, t, src in raw.get("own_closes") or []:
                st.own_closes[date.fromisoformat(d)] = (
                    float(p),
                    datetime.fromisoformat(t),
                    str(src),
                )
        return book
