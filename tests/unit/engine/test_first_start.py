"""First start outside US hours [O-39, O-84, final review B3].

The free sources as they behave then: Finnhub answers the last regular print and that day's
previous close until 09:30 ET, Alpaca (IEX) has no trade between 17:00 and 08:00 ET and its
daily bars stay a day behind until the open, and Yahoo trades before the open but gives the
close before last as "previous close". Thu 24 Dec 2026 is a half day (18:00 UK), Fri 25 a
holiday. GOOGL rose 4.9% on the 24th: any mix-up of closes would show that as a new move.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.market.calendar import NY
from newsengine.models import Freshness, ny_date
from newsengine.providers.price import yfinance
from tests.fakes.market import (
    FakeMarket,
    FakeNews,
    bus_events,
    engine_settings,
    iso,
    make_engine,
    uk,
)

WED, THU, FRI, SAT, MON = (
    (2026, 12, 23),
    (2026, 12, 24),
    (2026, 12, 25),
    (2026, 12, 26),
    (2026, 12, 28),
)
CFG: dict[str, Any] = {"providers": {"price": {"chain": ["finnhub", "alpaca", "yfinance"]}}}


class FreeSources(FakeMarket):
    def _last_print(self, sym: str, now: datetime, hours: tuple[int, int] | None) -> Any:
        """(price, time) of the last print; ``hours``: New York hours, None = regular session."""
        d = ny_date(now)
        while True:
            regular = self.calendar.regular_hours(d)
            if regular is not None:
                lo, hi = regular
                if hours is not None:
                    lo = datetime(d.year, d.month, d.day, hours[0], tzinfo=NY)
                    hi = datetime(d.year, d.month, d.day, hours[1], tzinfo=NY)
                if now >= lo:
                    at = min(now, hi)
                    return self.price(sym, at), at
            d -= timedelta(days=1)

    def _bar_days(self, now: datetime) -> tuple[date, date]:
        """Newest regular session that has opened, and the one before it."""
        days: list[date] = []
        d = ny_date(now)
        while len(days) < 2:
            regular = self.calendar.regular_hours(d)
            if regular is not None and now >= regular[0]:
                days.append(d)
            d -= timedelta(days=1)
        return days[0], days[1]

    def _close(self, sym: str, d: date) -> float:
        hours = self.calendar.regular_hours(d)
        assert hours is not None
        return self.price(sym, hours[1])

    def _finnhub_quote(self, sym: str, now: datetime) -> dict[str, Any]:
        c, at = self._last_print(sym, now, None)
        pc = self._close(sym, self._bar_days(now)[1])
        return {"c": c, "d": 0, "dp": 0, "h": c, "l": c, "o": c, "pc": pc, "t": int(at.timestamp())}

    def _alpaca_snap(self, sym: str, now: datetime) -> dict[str, Any]:
        p, at = self._last_print(sym, now, (8, 17))

        def bar(d: date) -> dict[str, Any]:
            c = min(now, self.calendar.regular_hours(d)[1])  # type: ignore[index]
            t = iso(datetime(d.year, d.month, d.day, tzinfo=NY))
            return {"t": t, "c": self.price(sym, c)}

        today, before = self._bar_days(now)
        trade = {"t": iso(at), "x": "V", "p": p, "s": 1}
        return {"latestTrade": trade, "dailyBar": bar(today), "prevDailyBar": bar(before)}

    def yahoo(self, tickers: list[str]) -> dict[str, dict[str, Any]]:
        now = self.clock.now()
        out = {}
        for s in tickers:
            c, at = self._last_print(s, now, None)
            p, traded = self._last_print(s, now, (4, 20))
            out[s] = {
                "regularMarketPrice": c,
                "regularMarketTime": at.timestamp(),
                "regularMarketPreviousClose": self._close(s, self._bar_days(now)[1]),
                "preMarketPrice": p,
                "preMarketTime": traded.timestamp(),
            }
        return out


async def _first_start(
    monkeypatch: pytest.MonkeyPatch,
    start: datetime,
    *,
    fall: datetime | None = None,
    news: datetime | None = None,
    chain: Sequence[str] = ("finnhub", "alpaca", "yfinance"),
) -> tuple[Any, FakeClock, FreeSources]:
    clock = FakeClock(start)
    market = FreeSources(clock)
    market.set_move("GOOGL", uk(*THU, 16, 40), 4.9)
    if fall is not None:
        market.set_move("AMZN", fall, -5.0)
    for i, (source, title) in enumerate(
        (
            ("Reuters", "Nvidia CEO Jensen Huang steps down"),
            ("Bloomberg", "Nvidia CEO Jensen Huang to step down"),
        )
    ):
        if news is not None:
            url = f"https://www.{source.lower()}.com/huang"
            at = news + timedelta(minutes=i)
            market.add_news(FakeNews("NVDA", at, title, url, source, id=70 + i))
    monkeypatch.setattr(yfinance, "_default_fns", lambda: (market.yahoo, lambda *a: []))
    cfg = engine_settings(providers={"price": {"chain": list(chain)}})
    eng = make_engine(clock, market, cfg=cfg)
    await eng.start()
    await clock.run_until(start + timedelta(minutes=2))
    return eng, clock, market


def _known(eng: Any, now: datetime, close_day: tuple[int, int, int]) -> None:
    """Every stock has a price and the right, confirmed close; nothing is on hold."""
    for sym in eng.symbols:
        ref = eng.book.current_ref(sym, now)
        assert eng.book.state(sym, now).price is not None
        assert ref is not None and not ref.provisional and ny_date(ref.time) == date(*close_day)
        close = eng.calendar.regular_hours(date(*close_day))[1]
        assert ref.price == pytest.approx(eng.test_market.price(sym, close))


STARTS = [  # first start, the day whose close counts then, first price fall, its alert at most by
    pytest.param(uk(*THU, 22, 30), WED, uk(*MON, 9, 20), id="thu-24-22:30"),
    pytest.param(uk(*FRI, 11, 0), THU, uk(*MON, 9, 20), id="fri-25-11:00"),
    pytest.param(uk(*SAT, 11, 0), THU, uk(*MON, 9, 20), id="sat-26-11:00"),
    pytest.param(uk(*MON, 8, 50), THU, uk(*MON, 9, 20), id="mon-28-08:50"),
    pytest.param(uk(*MON, 9, 30), THU, uk(*MON, 9, 50), id="mon-28-09:30"),
    pytest.param(uk(2026, 12, 17, 8, 50), (2026, 12, 15), uk(2026, 12, 17, 9, 20), id="thu-17"),
]


@pytest.mark.parametrize(("start", "close_day", "fall"), STARTS)
async def test_first_start(
    monkeypatch: pytest.MonkeyPatch,
    start: datetime,
    close_day: tuple[int, int, int],
    fall: datetime,
) -> None:
    eng, clock, market = await _first_start(monkeypatch, start, fall=fall)
    eng.test_market = market
    _known(eng, clock.now(), close_day)
    hold = (await eng.health())["price_alerts"]
    print("two minutes after the start:", hold["why"] or "nothing on hold")
    if eng.price_poller.due_now(clock.now()) is False:
        assert not hold["on_hold"]
    await clock.run_until(fall + timedelta(minutes=20))
    alerts = await bus_events(eng, "alert")
    assert [a.payload["tickers"] for a in alerts] == [["AMZN"]]  # and not Thursday's GOOGL
    print("fall at", fall, "alert at", alerts[0].ts)
    assert alerts[0].payload["move_pct"] == pytest.approx(-5.0, abs=0.01)
    await eng.stop()


async def test_critical_story_on_the_holiday(monkeypatch: pytest.MonkeyPatch) -> None:
    """Started Thu 24 Dec 22:30, awake on the 25th: a pop-up. Asleep then: Saturday's digest."""
    for awake in (True, False):
        eng, clock, _ = await _first_start(monkeypatch, uk(*THU, 22, 30), news=uk(*FRI, 11, 0))
        await clock.run_until(uk(*THU, 23, 0))
        wake = uk(*FRI, 10, 0) if awake else uk(*SAT, 10, 0)
        clock.advance((wake - clock.now()).total_seconds(), sleep_gap=True)
        await clock.run_until(wake + timedelta(hours=2))
        pushed = [e for e in await bus_events(eng, "alert") if e.payload["tickers"] == ["NVDA"]]
        digests = await bus_events(eng, "digest")
        told = [i for d in digests for i in d.payload["items"] if i["ticker"] == "NVDA"]
        assert (len(pushed), len(told)) == ((1, 0) if awake else (0, 1))
        for e in pushed:
            assert e.ts < uk(*FRI, 11, 10)
        await eng.stop()


async def test_story_reaches_him_when_no_price_could_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No internet on the first evening; it is back at the wake on Saturday."""
    clock = FakeClock(uk(*THU, 22, 30))
    market = FreeSources(clock)
    market.down_windows.append((uk(*THU, 22, 0), uk(*SAT, 10, 0)))
    for i, source in enumerate(("Reuters", "Bloomberg")):
        title = ("Nvidia CEO Jensen Huang steps down", "Nvidia CEO Jensen Huang to step down")[i]
        url = f"https://www.{source.lower()}.com/huang"
        market.add_news(FakeNews("NVDA", uk(*FRI, 11, i), title, url, source, id=70 + i))
    monkeypatch.setattr(yfinance, "_default_fns", lambda: None)
    eng = make_engine(clock, market, cfg=engine_settings(**CFG))
    await eng.start()
    await clock.run_until(uk(*THU, 23, 0))
    clock.advance((uk(*SAT, 10, 0) - clock.now()).total_seconds(), sleep_gap=True)
    await clock.run_until(uk(*SAT, 11, 0))
    [digest] = await bus_events(eng, "digest")
    assert [i["ticker"] for i in digest.payload["items"]] == ["NVDA"]
    await eng.stop()


async def test_closed_hours_are_read_once_not_all_night(monkeypatch: pytest.MonkeyPatch) -> None:
    eng, clock, market = await _first_start(monkeypatch, uk(*FRI, 11, 0))
    before = market.calls["finnhub.io/api/v1/quote"]
    assert before == 5
    await clock.run_until(uk(*SAT, 11, 0))
    assert market.calls["finnhub.io/api/v1/quote"] == before
    clock.advance(4 * 3600, sleep_gap=True)
    await clock.run_until(clock.now() + timedelta(minutes=30))
    assert market.calls["finnhub.io/api/v1/quote"] == before + 5  # once after a long sleep
    await eng.stop()


@pytest.mark.parametrize("chain", [("finnhub",), ("alpaca",), ("finnhub", "yfinance")])
async def test_one_source_is_enough_for_the_right_close(
    monkeypatch: pytest.MonkeyPatch, chain: tuple[str, ...]
) -> None:
    """Started in the pre-market with old answers only: closes are used, the price shows as old."""
    eng, clock, market = await _first_start(monkeypatch, uk(*MON, 9, 30), chain=chain)
    eng.test_market = market
    _known(eng, clock.now(), THU)
    fresh = eng.book.state("NVDA", clock.now()).freshness
    assert fresh is (Freshness.FRESH if "yfinance" in chain else Freshness.DEAD)
    await eng.stop()


async def test_price_state_is_steady_before_the_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Yahoo is asked every 5 minutes: from 09:10 to 12:50 UK its price never turns old."""
    eng, clock, _ = await _first_start(monkeypatch, uk(*MON, 8, 50))
    await clock.run_until(uk(*MON, 9, 10))
    while clock.now() < uk(*MON, 12, 50):
        await clock.run_until(clock.now() + timedelta(seconds=30))
        assert eng.book.state("NVDA", clock.now()).freshness is Freshness.FRESH, clock.now()
    changes = [e for e in await bus_events(eng, "status") if e.payload["kind"] == "staleness"]
    assert len([e for e in changes if e.payload["ticker"] == "NVDA"]) <= 2
    await eng.stop()
