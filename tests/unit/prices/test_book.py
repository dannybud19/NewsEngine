"""PriceBook: pinned reference close, move_day, confirmation, freshness, history, snapshot
(ARCH 7.2, 8) [D-02, D-16, O-21, O-24, O-35, O-39]."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.models import (
    BarRes,
    Confidence,
    Freshness,
    PriceBar,
    PriceTick,
    ReferenceType,
    Session,
)
from newsengine.prices.book import PriceBook, RefCandidate
from newsengine.prices.rollup import bars_to_bars, ticks_to_bars
from tests.fakes.prices import (
    ALPACA_SNAPSHOTS,
    CAL,
    FINNHUB_QUOTE,
    build_service,
    et,
    finnhub_body,
    quote,
    settings,
)

D16, D17 = date(2026, 12, 16), date(2026, 12, 17)


@pytest.fixture
def book() -> PriceBook:
    return PriceBook(CAL, settings())


def pinned_at_100(book: PriceBook, at: datetime) -> None:
    """A dated Alpaca close of 100 for 16 Dec, offered on 17 Dec."""
    book.observe_reference(quote(100.0, at, src="alpaca", pc=100.0, pc_date=D16))


def test_move_day_vs_previous_regular_close(book: PriceBook) -> None:
    # our own last regular tick before the 13:00 ET early close on Christmas Eve
    book.update(quote(190.0, et(2026, 12, 24, 12, 59)))
    now = et(2026, 12, 28, 5, 0)  # Monday pre-market, after the Christmas break
    s = book.update(quote(195.0, now, pc=188.0))  # undated pc from Finnhub is ignored
    assert s.reference_type is ReferenceType.PREV_REGULAR_CLOSE
    assert s.ref_price == 190.0 and s.ref_source == "own" and not s.ref_provisional
    assert s.ref_time == datetime(2026, 12, 24, 18, 0, tzinfo=UTC)  # 13:00 ET
    assert s.move_day == pytest.approx((195 - 190) / 190 * 100)
    assert s.session is Session.PRE and s.session_day == date(2026, 12, 28)


def test_dated_close_with_the_wrong_date_is_not_pinned(book: PriceBook) -> None:
    at = et(2026, 12, 28, 9, 0)
    book.update(quote(195.0, at, src="alpaca", pc=187.0, pc_date=date(2026, 12, 23)))
    s = book.state("NVDA", at)
    assert s.ref_provisional is False and s.ref_price is None  # nothing dated for 24 Dec
    book.update(quote(195.0, at, src="alpaca", pc=190.0, pc_date=date(2026, 12, 24)))
    assert book.state("NVDA", at).ref_price == 190.0


def test_stale_prior_day_close_at_0400_et(book: PriceBook) -> None:
    # 16 Dec closed +5% at 105 (we recorded our own last regular tick at 15:59 ET)
    book.update(quote(105.0, et(2026, 12, 16, 15, 59), pc=100.0))
    # 04:00 ET on 17 Dec: Finnhub still serves the day-before close (100) as pc
    s1 = book.update(quote(105.2, et(2026, 12, 17, 4, 0), pc=100.0))
    s2 = book.update(quote(105.3, et(2026, 12, 17, 4, 3), pc=100.0))
    for s in (s1, s2):
        assert s.ref_price == 105.0 and s.ref_source == "own"
        assert s.move_day is not None and 0 < s.move_day < 0.3
        assert s.confirmed_levels == ()
    # without our own close, the same pc would only be a provisional reference
    other = PriceBook(CAL, settings())
    s3 = other.update(quote(105.2, et(2026, 12, 17, 4, 0), pc=100.0))
    assert s3.ref_provisional and s3.confidence is Confidence.LOW


def test_failover_mid_session_keeps_reference(book: PriceBook) -> None:
    book.update(quote(100.0, et(2026, 12, 16, 15, 58)))  # own close for 16 Dec
    for minute in range(0, 60, 15):
        book.update(quote(102.0, et(2026, 12, 17, 10, minute), pc=100.0))
    before = book.state("NVDA", et(2026, 12, 17, 10, 59))
    # 11:00 ET: Finnhub fails, Alpaca serves; its dated pc is 0.4% lower, move is 3.8%
    for minute in (0, 1, 2):
        s = book.update(
            quote(103.8, et(2026, 12, 17, 11, minute), src="alpaca", pc=99.6, pc_date=D16)
        )
        assert s.ref_price == before.ref_price == 100.0
        assert s.ref_source == before.ref_source == "own"
        assert s.move_day == pytest.approx(3.8)
        assert s.confirmed_levels == ()  # vs 99.6 it would be 4.2% and confirm
        assert s.provider == "alpaca"
        assert not s.ref_mismatch  # 0.4% gap is inside the 0.5% tolerance


def test_reference_pinned_once_per_session_day(book: PriceBook) -> None:
    s = book.update(quote(101.0, et(2026, 12, 17, 4, 0), src="alpaca", pc=100.0, pc_date=D16))
    assert (s.ref_price, s.session_day) == (100.0, D17)
    s = book.update(quote(102.0, et(2026, 12, 17, 15, 0), src="alpaca", pc=101.0, pc_date=D16))
    assert s.ref_price == 100.0  # first dated close wins for the whole day
    s = book.update(quote(103.0, et(2026, 12, 18, 3, 59), src="alpaca", pc=110.0, pc_date=D17))
    assert (s.ref_price, s.session_day) == (100.0, D17)  # 03:59 ET is still the 17th
    snap = json.loads(json.dumps(book.to_snapshot()))
    restored = PriceBook.from_snapshot(snap, CAL, settings())
    assert restored.state("NVDA", et(2026, 12, 18, 3, 59)).ref_price == 100.0
    for b in (book, restored):  # re-pinned at 04:00 ET, not before
        s = b.update(quote(111.0, et(2026, 12, 18, 4, 0), src="alpaca", pc=110.0, pc_date=D17))
        assert (s.ref_price, s.session_day) == (110.0, date(2026, 12, 18))
        assert s.ref_time == datetime(2026, 12, 17, 21, 0, tzinfo=UTC)


def test_undated_close_is_provisional(book: PriceBook) -> None:
    s = book.update(quote(101.0, et(2026, 12, 17, 5, 0), pc=100.0))  # first ever run
    assert s.ref_provisional and s.ref_price == 100.0 and s.ref_source == "finnhub"
    assert s.confidence is Confidence.LOW
    assert book.latest_view("NVDA", et(2026, 12, 17, 5, 0)).ref_provisional  # type: ignore[union-attr]
    s = book.update(quote(101.0, et(2026, 12, 17, 8, 0), src="alpaca", pc=100.2, pc_date=D16))
    assert not s.ref_provisional and s.ref_price == 100.2 and s.ref_source == "alpaca"
    s = book.update(quote(101.0, et(2026, 12, 17, 9, 31), pc=100.0))
    assert s.ref_price == 100.2 and s.confidence is Confidence.HIGH


def test_dated_cross_check_gap_flags_the_day(book: PriceBook) -> None:
    book.update(quote(100.0, et(2026, 12, 16, 15, 59)))
    s = book.update(quote(101.0, et(2026, 12, 17, 9, 45), src="alpaca", pc=100.8, pc_date=D16))
    # step 1: a dated provider close pins first; our own close cross-checks it (0.8% gap)
    assert s.ref_price == 100.8 and s.ref_mismatch and s.confidence is Confidence.LOW
    s = book.update(quote(101.0, et(2026, 12, 18, 9, 45)))  # next day: flag reset
    assert not s.ref_mismatch


def test_pin_reference_direct_api(book: PriceBook) -> None:
    ref = book.pin_reference("NVDA", D17, [RefCandidate(100.0, "x", None)])
    assert ref is not None and ref.provisional
    ref = book.pin_reference("NVDA", D17, [RefCandidate(99.0, "y", D16)])
    assert ref is not None and not ref.provisional and ref.price == 99.0
    assert book.pin_reference("AAPL", D17, []) is None
    book.seed_close("AAPL", D16, 250.0)
    assert book.pin_reference("AAPL", D17, []).price == 250.0  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        book.seed_close("AAPL", date(2026, 12, 25), 1.0)


def test_price_at_and_move_since(book: PriceBook) -> None:
    t = datetime(2026, 12, 17, 14, 0, tzinfo=UTC)
    for minutes, price in ((0, 100.0), (5, 101.0), (20, 101.8), (90, 90.0)):
        book.update(quote(price, t + timedelta(minutes=minutes)))
    at = t + timedelta(minutes=3)
    assert book.price_at("NVDA", at) == 100.0
    assert book.price_at("NVDA", t - timedelta(seconds=1)) is None
    assert book.move_since("NVDA", at, 60) == pytest.approx(1.8)  # the 14:20 print; 15:30 is out
    assert book.move_since("NVDA", t - timedelta(hours=1), 60) == 0.0  # no price then


def test_history_kept_72h(book: PriceBook) -> None:
    t = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
    book.update(quote(100.0, t))
    book.update(quote(101.0, t + timedelta(hours=73)))
    assert book.price_at("NVDA", t + timedelta(hours=1)) is None


def test_confirmation_needs_two_polls(book: PriceBook) -> None:
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    s = book.update(quote(104.1, et(2026, 12, 17, 10, 0)))
    assert s.move_day == pytest.approx(4.1) and s.confirmed_levels == ()
    s = book.update(quote(104.1, et(2026, 12, 17, 10, 1)))
    assert s.confirmed_levels == (4.0,)
    s = book.update(quote(103.0, et(2026, 12, 17, 10, 2)))
    assert s.confirmed_levels == () and s.high_water == pytest.approx(4.1)
    book.update(quote(95.9, et(2026, 12, 17, 10, 3)))  # direction flip restarts the count
    s = book.update(quote(95.8, et(2026, 12, 17, 10, 4)))
    assert s.confirmed_levels == (4.0,) and s.high_water == pytest.approx(-4.2)


def test_extended_confirmation_needs_three_minutes(book: PriceBook) -> None:
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    assert book.update(quote(104.5, et(2026, 12, 17, 16, 30))).session is Session.POST
    assert book.update(quote(104.5, et(2026, 12, 17, 16, 31))).confirmed_levels == ()
    assert book.update(quote(104.5, et(2026, 12, 17, 16, 33))).confirmed_levels == (4.0,)


def test_extended_label_and_low_confidence(book: PriceBook) -> None:
    pinned_at_100(book, et(2026, 12, 17, 4, 0))
    s = book.update(quote(101.0, et(2026, 12, 17, 6, 0)))
    assert s.extended and s.session is Session.PRE and s.confidence is Confidence.LOW
    view = book.latest_view("NVDA", et(2026, 12, 17, 6, 0))
    assert view is not None and view.extended and view.confidence is Confidence.LOW
    s = book.update(quote(101.0, et(2026, 12, 17, 10, 0)))
    assert not s.extended and s.confidence is Confidence.HIGH


def test_freshness_transitions(book: PriceBook) -> None:
    t = et(2026, 12, 17, 10, 0)
    pinned_at_100(book, t)
    book.update(quote(101.0, t))
    assert book.state("NVDA", t + timedelta(seconds=60)).freshness is Freshness.FRESH
    assert book.state("NVDA", t + timedelta(seconds=121)).freshness is Freshness.STALE
    assert book.state("NVDA", t + timedelta(seconds=599)).freshness is Freshness.STALE
    dead = book.state("NVDA", t + timedelta(seconds=601))
    assert dead.freshness is Freshness.DEAD and dead.price == 101.0
    saturday = book.state("NVDA", et(2026, 12, 19, 12, 0))
    assert saturday.session is Session.CLOSED and saturday.freshness is Freshness.FRESH
    post = et(2026, 12, 17, 17, 0)
    book.update(quote(101.0, post))
    assert book.state("NVDA", post + timedelta(minutes=20)).freshness is Freshness.STALE
    assert book.state("NVDA", post + timedelta(minutes=31)).freshness is Freshness.DEAD
    assert book.freshness(Session.REGULAR, None) is Freshness.DEAD


async def test_all_providers_down_keeps_last_price_stale() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0))
    service, _, book = build_service(clock)
    with respx.mock() as mock:
        fh = mock.get(FINNHUB_QUOTE).respond(json=finnhub_body(101.0, 100.0, clock.now()))
        assert len(await service.poll(["NVDA"])) == 1
        clock.advance(300)
        fh.respond(503)
        mock.get(ALPACA_SNAPSHOTS).respond(500)
        assert await service.poll(["NVDA"]) == []
    assert service.last_error is not None
    view = book.latest_view("NVDA", clock.now())
    assert view is not None and view.price == 101.0  # never blank [D-02]
    assert view.stale and view.freshness is Freshness.STALE and view.age_s == 300
    assert [v.symbol for v in book.latest_views(clock.now())] == ["NVDA"]


def test_snapshot_roundtrip(book: PriceBook) -> None:
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    book.update(quote(100.0, et(2026, 12, 16, 15, 59), ticker="AAPL"))
    for minute in (0, 1):
        book.update(quote(104.2, et(2026, 12, 17, 10, minute)))
    book.update(quote(104.3, et(2026, 12, 17, 10, 2)))
    book.set_disagreement("NVDA", True)
    now = et(2026, 12, 17, 10, 2)
    data = json.loads(json.dumps(book.to_snapshot()))
    restored = PriceBook.from_snapshot(data, CAL, settings())
    for sym in ("NVDA", "AAPL"):
        assert restored.state(sym, now) == book.state(sym, now)
    assert restored.price_at("NVDA", et(2026, 12, 17, 10, 1, 30)) == 104.2
    # confirm counters survive: one more poll keeps 4.0 confirmed, AAPL pins its own close
    assert restored.update(quote(104.4, et(2026, 12, 17, 10, 3))).confirmed_levels == (4.0,)
    assert restored.update(quote(250.0, now, ticker="AAPL")).ref_source == "own"
    assert PriceBook.from_snapshot({"version": 99}, CAL, settings()).tickers == []


def test_state_needs_a_time_source() -> None:
    bare = PriceBook(CAL, settings())
    with pytest.raises(ValueError):
        bare.state("NVDA")
    clocked = PriceBook(CAL, settings(), clock=FakeClock(et(2026, 12, 17, 10, 0)))
    assert clocked.state("NVDA").price is None and clocked.latest_view("NVDA") is None


# ------------------------------------------------------------------ review #16 fixes


def test_previous_day_pin_never_carried(book: PriceBook) -> None:
    """Item 1: a new session day with nothing usable has no reference, not yesterday's."""
    d15 = date(2026, 12, 15)
    s = book.update(quote(100.0, et(2026, 12, 16, 10, 0), src="alpaca", pc=95.0, pc_date=d15))
    assert s.ref_price == 95.0
    # 04:00 ET on the 17th, before any poll: yesterday's pin is not today's reference
    early = book.state("NVDA", et(2026, 12, 17, 4, 0))
    assert early.ref_price is None and early.move_day is None
    assert early.confidence is Confidence.LOW
    # first quotes of the day carry a wrongly dated close only
    for minute in (0, 1):
        s = book.update(
            quote(104.5, et(2026, 12, 17, 9, 30 + minute), src="alpaca", pc=95.0, pc_date=d15)
        )
    assert s.ref_price is None and s.ref_time is None and s.move_day is None
    assert s.confirmed_levels == () and s.confidence is Confidence.LOW
    view = book.latest_view("NVDA", et(2026, 12, 17, 9, 31))
    assert view is not None and view.prev_close is None and view.move_day_pct is None


def test_own_close_pins_a_new_day_lazily(book: PriceBook) -> None:
    book.update(quote(100.0, et(2026, 12, 18, 15, 59)))  # Friday's own close
    s = book.state("NVDA", et(2026, 12, 19, 12, 0))  # Saturday, no poll
    assert s.ref_price == 100.0 and s.ref_source == "own" and s.move_day == 0.0


def test_repin_resets_confirmations_and_high_water(book: PriceBook) -> None:
    """Item 2: provisional stale pc 100 confirms 4%; the dated close 105 must undo that."""
    book.update(quote(105.3, et(2026, 12, 17, 9, 31), pc=100.0))
    s = book.update(quote(105.3, et(2026, 12, 17, 9, 32), pc=100.0))
    assert s.ref_provisional and s.confirmed_levels == (4.0,)
    book.observe_reference(
        quote(105.3, et(2026, 12, 17, 9, 32), src="alpaca", pc=105.0, pc_date=D16)
    )
    s = book.state("NVDA", et(2026, 12, 17, 9, 32))
    assert not s.ref_provisional and s.ref_price == 105.0
    assert s.confirmed_levels == ()
    assert s.high_water == pytest.approx((105.3 - 105) / 105 * 100)
    # and a real 4% move vs the new reference must be confirmed afresh (two new polls)
    assert book.update(quote(109.4, et(2026, 12, 17, 9, 33))).confirmed_levels == ()
    assert book.update(quote(109.4, et(2026, 12, 17, 9, 34))).confirmed_levels == (4.0,)


def test_repeated_provider_timestamp_is_not_a_confirm_poll(book: PriceBook) -> None:
    """Item 4: same observed_at fetched twice is one observation."""
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    t = et(2026, 12, 17, 10, 0)
    book.update(quote(104.2, t))
    s = book.update(quote(104.2, t + timedelta(seconds=60), observed=t))
    assert s.confirmed_levels == ()
    older = book.update(quote(99.0, t + timedelta(seconds=90), observed=t - timedelta(minutes=1)))
    assert older.price == 104.2 and older.confirmed_levels == ()


def test_extended_span_uses_provider_time(book: PriceBook) -> None:
    """Item 4: one thin print seen for 3 minutes of fetches is not 3 minutes of trading."""
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    t = et(2026, 12, 17, 16, 30)
    book.update(quote(104.5, t))
    s = book.update(quote(104.5, t + timedelta(minutes=3), observed=t + timedelta(seconds=30)))
    assert s.confirmed_levels == ()  # 30 s of provider time
    s = book.update(quote(104.5, t + timedelta(minutes=4), observed=t + timedelta(minutes=3)))
    assert s.confirmed_levels == (4.0,)


def test_own_close_from_close_print_fetched_after_the_bell(book: PriceBook) -> None:
    """Item 7: the 16:00:00 print fetched at 16:01 (session POST) is our own close."""
    close = et(2026, 12, 16, 16, 0)
    q = quote(101.5, close + timedelta(minutes=1), observed=close)
    assert q.session is Session.POST
    book.update(q)
    book.update(quote(102.0, et(2026, 12, 16, 16, 30)))  # after-hours print: not the close
    s = book.update(quote(102.0, et(2026, 12, 17, 4, 0)))
    assert s.ref_price == 101.5 and s.ref_source == "own"


def test_rollup_daily_bar_cannot_seed_the_close(book: PriceBook) -> None:
    """Item 8: a rollup 1d bar's close includes after-hours; only provider 1d bars seed."""
    ticks = [
        PriceTick(
            ts=et(2026, 12, 16, 15, 59),
            symbol="NVDA",
            source="f",
            price=100.0,
            session=Session.REGULAR,
        ),
        PriceTick(
            ts=et(2026, 12, 16, 15, 59, 30),
            symbol="NVDA",
            source="f",
            price=100.5,
            session=Session.REGULAR,
        ),
    ]
    rolled = bars_to_bars(ticks_to_bars(ticks, "1h"), "1d")[0]
    assert rolled.session is None  # even an all-regular day is not marked regular
    with pytest.raises(ValueError):
        book.seed_close_bar(rolled)
    provider_bar = PriceBar(
        symbol="NVDA",
        res=BarRes.D1,
        t=et(2026, 12, 16, 0, 0),
        o=99.0,
        h=101.0,
        l=98.0,
        c=100.0,
        session=Session.REGULAR,
    )
    book.seed_close_bar(provider_bar)
    assert book.update(quote(101.0, et(2026, 12, 17, 4, 0))).ref_price == 100.0


# ------------------------------------------------------------------ after hours [O-76]


def test_after_hours_move_measured_from_todays_close(book: PriceBook) -> None:
    """O-76: up 3% in the day, then -5% after earnings shows about -5% after hours (it used to
    show -2.15% against yesterday's close). Both values are kept."""
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    book.update(quote(103.0, et(2026, 12, 17, 15, 58)))
    s = book.update(quote(103.0, et(2026, 12, 17, 16, 0)))  # the closing print
    assert s.reference_type is ReferenceType.PREV_REGULAR_CLOSE  # not after the bell yet
    s = book.update(quote(97.85, et(2026, 12, 17, 16, 40)))
    assert s.session is Session.POST
    assert s.reference_type is ReferenceType.SESSION_CLOSE
    assert s.ref_price == 103.0 and s.ref_time == et(2026, 12, 17, 16, 0)
    assert s.move_day == pytest.approx(-5.0)
    assert s.prev_close_price == 100.0 and s.move_prev_close == pytest.approx(-2.15)
    # the API view keeps the day move against the previous close
    view = book.latest_view("NVDA", et(2026, 12, 17, 16, 40))
    assert view is not None and view.prev_close == 100.0
    assert view.move_day_pct == pytest.approx(-2.15)


def test_pre_market_keeps_previous_close(book: PriceBook) -> None:
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    book.update(quote(103.0, et(2026, 12, 17, 16, 0)))
    s = book.update(quote(101.0, et(2026, 12, 18, 5, 0)))  # next day pre-market
    assert s.session is Session.PRE
    assert s.reference_type is ReferenceType.PREV_REGULAR_CLOSE
    assert s.ref_price == 103.0  # yesterday's close is now the previous close
    assert s.move_day == pytest.approx((101 - 103) / 103 * 100)


def test_after_hours_without_own_close_keeps_previous_close(book: PriceBook) -> None:
    pinned_at_100(book, et(2026, 12, 17, 9, 0))
    book.update(quote(103.0, et(2026, 12, 17, 14, 0)))  # nothing near the bell
    s = book.update(quote(97.85, et(2026, 12, 17, 16, 40)))
    assert s.reference_type is ReferenceType.PREV_REGULAR_CLOSE and s.ref_price == 100.0


# ------------------------------------------------------------------ a price of an earlier day


def test_a_price_of_an_earlier_day_keeps_the_move_of_that_day(book: PriceBook) -> None:
    """On Saturday, and at 04:00 ET before the first trade, the page shows Friday's price under
    Friday's date. Against Friday's own close every stock would read "0.0% on Friday"."""
    thursday = date(2026, 12, 17)
    book.update(
        quote(96.0, et(2026, 12, 18, 15, 59), src="alpaca", pc=100.0, pc_date=thursday)
    )  # -4%
    for later in (et(2026, 12, 18, 22, 0), et(2026, 12, 19, 12, 0), et(2026, 12, 21, 4, 1)):
        restored = PriceBook.from_snapshot(book.to_snapshot(), CAL, settings())
        for one in (book, restored):
            view = one.latest_view("NVDA", later)
            assert view is not None and view.prev_close == 100.0
            assert view.move_day_pct == pytest.approx(-4.0)
            assert view.prev_close_time == et(2026, 12, 17, 16, 0)
    # What the alerts are measured from has moved on, as before.
    assert book.state("NVDA", et(2026, 12, 21, 4, 1)).ref_price == 96.0
    # The first trade of the new day starts a new move.
    now = et(2026, 12, 21, 4, 5)
    book.update(quote(97.0, now))
    view = book.latest_view("NVDA", now)
    assert view is not None and view.prev_close == 96.0
    assert view.move_day_pct == pytest.approx(100 / 96)


def test_first_start_on_a_weekend_shows_the_move_of_friday(book: PriceBook) -> None:
    now = et(2026, 12, 19, 12, 0)
    seen = quote(
        96.0, now, src="alpaca", pc=100.0, pc_date=D17, observed=et(2026, 12, 18, 19, 55)
    )
    seen = seen.model_copy(update={"day_close": 95.5, "day_close_date": date(2026, 12, 18)})
    book.offer_stale(seen)
    view = book.latest_view("NVDA", now)
    assert view is not None and view.move_day_pct == pytest.approx(-4.0)


def test_no_move_is_made_up_for_an_earlier_day(book: PriceBook) -> None:
    """Friday's close alone does not say how Friday went."""
    book.update(quote(96.0, et(2026, 12, 18, 15, 59)))
    view = book.latest_view("NVDA", et(2026, 12, 19, 12, 0))
    assert view is not None and view.price == 96.0
    assert view.move_day_pct is None and view.prev_close is None
