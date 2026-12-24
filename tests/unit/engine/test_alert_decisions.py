"""Package P2a through the whole engine: dead prices, the work-start digest, the named cause.

Every behaviour is also run with a restart in the middle: one push, never two."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.models import Alert, AlertKind
from newsengine.store.memory import InMemoryStore
from tests.fakes.market import FakeMarket, FakeNews, bus_events, engine_settings, make_engine, uk

THU, FRI = (2026, 12, 17), (2026, 12, 18)
EXIT = ("Apple CEO Tim Cook to step down in January", "Tim Cook steps down as Apple CEO")


class ThinMarket(FakeMarket):
    """No trades between two times: quotes keep coming, dated at the last trade."""

    quiet: tuple[datetime, datetime] | None = None

    def last_trade(self) -> datetime:
        now = self.clock.now()
        return self.quiet[0] if self.quiet and self.quiet[0] <= now < self.quiet[1] else now

    def _finnhub_quote(self, sym: str, now: datetime) -> dict[str, Any]:
        at = self.last_trade()
        row = super()._finnhub_quote(sym, now)
        return {**row, "c": self.price(sym, at), "t": int(at.timestamp())}

    def _alpaca_snap(self, sym: str, now: datetime) -> dict[str, Any]:
        at = self.last_trade()
        row = super()._alpaca_snap(sym, now)
        trade = {**row["latestTrade"], "p": self.price(sym, at), "t": at.isoformat()}
        return {**row, "latestTrade": trade}


def say(m: FakeMarket, ticker: str, at: datetime, *rows: tuple[str, str]) -> None:
    for i, (source, title) in enumerate(rows):
        url = f"https://www.{source.lower()}.com/{at:%Y%m%d%H%M}/{ticker.lower()}-{i}.html"
        m.add_news(FakeNews(ticker, at, title, url, source))


def newsrooms(*titles: str) -> list[tuple[str, str]]:
    return list(zip(("Reuters", "Bloomberg", "CNBC"), titles, strict=False))


async def run(
    m: FakeMarket,
    tmp_path: Path,
    until: datetime,
    *,
    restart_at: datetime | None = None,
    keep_rows: bool = True,
    lid_closed: tuple[datetime, datetime] | None = None,
) -> Any:
    """The day until ``until``. ``restart_at`` stops the process and starts a new one on the
    same state folder; ``keep_rows=False`` also loses the store, as without a database."""
    clock = m.clock
    assert isinstance(clock, FakeClock)
    cfg = engine_settings()
    store = InMemoryStore()

    log = MemoryEventLog()  # one log for both runs, like the SQLite one

    def new(rows: InMemoryStore) -> Any:
        return make_engine(clock, m, store=rows, cfg=cfg, state_dir=tmp_path, event_log=log)

    eng = new(store)
    await eng.start()
    if lid_closed is not None:
        await clock.run_until(lid_closed[0])
        clock.advance((lid_closed[1] - clock.now()).total_seconds(), sleep_gap=True)
    if restart_at is not None:
        await clock.run_until(restart_at)
        await eng.stop()
        eng = new(store if keep_rows else InMemoryStore())
        await eng.start()
    await clock.run_until(until)
    return eng


async def pushes(eng: Any) -> list[Alert]:
    return [Alert.model_validate(e.payload) for e in await bus_events(eng, "alert")]


# ------------------------------------------------------------------ dead price [O-84]
@pytest.mark.parametrize("restart", [None, "rows kept", "rows lost"])
async def test_ceo_exit_on_a_dead_price_alerts_at_once(tmp_path: Path, restart: str | None) -> None:
    clock = FakeClock(uk(*THU, 9, 30))
    m = ThinMarket(clock)
    m.set_move("AAPL", uk(*THU, 9, 0), -1.2)
    m.quiet = (uk(*THU, 9, 10), uk(*THU, 14, 0))  # no pre-market trades
    say(m, "AAPL", uk(*THU, 10), *newsrooms(*EXIT))
    eng = await run(
        m,
        tmp_path,
        uk(*THU, 15),
        restart_at=uk(*THU, 10, 20) if restart else None,
        keep_rows=restart != "rows lost",
    )
    [a] = await pushes(eng)
    assert a.kind is AlertKind.CRITICAL_NEWS and a.price_stale
    assert uk(*THU, 10) <= a.created_at <= uk(*THU, 10, 5)
    line = eng.composer.message(a)
    assert "no live price" in line and "%" not in line and "Cook" in line
    assert a.move_pct == pytest.approx(-1.2)  # kept for the gates, never shown
    await eng.stop()


async def test_a_dead_price_never_makes_a_price_alert(tmp_path: Path) -> None:
    clock = FakeClock(uk(*THU, 14, 40))
    m = ThinMarket(clock)
    m.set_move("NVDA", uk(*THU, 14, 45), -5.0)
    m.quiet = (uk(*THU, 14, 45, 30), uk(*THU, 17, 0))  # one print at -5%, then nothing
    eng = await run(m, tmp_path, uk(*THU, 16, 30))
    assert await eng.store.alerts(limit=10) == []
    await eng.stop()


# ------------------------------------------------------------------ work-start digest [O-82]
def ruling_at_lunch(m: FakeMarket) -> None:
    """Named and confirmed, but not a critical type, and the price is flat: a digest row."""
    title = "Judge rules Google must share search data with rivals"
    say(m, "GOOGL", uk(*THU, 13), *newsrooms(title, title))


async def digests(eng: Any) -> list[tuple[str, datetime, list[str]]]:
    return [
        (e.payload["reason"], e.ts, [i["ticker"] for i in e.payload["items"]])
        for e in await bus_events(eng, "digest")
    ]


@pytest.mark.parametrize("restart", [None, (17, 30), (9, 5)])
async def test_a_quiet_row_of_the_day_is_in_the_next_digest_once(
    tmp_path: Path, restart: tuple[int, int] | None
) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 12, 30)))
    ruling_at_lunch(m)
    day = THU if restart == (17, 30) else FRI
    eng = await run(m, tmp_path, uk(*FRI, 11), restart_at=uk(*day, *restart) if restart else None)
    [(reason, at, tickers)] = await digests(eng)
    assert reason == "work_start" and at == uk(*FRI, 9) and tickers == ["GOOGL"]
    assert await pushes(eng) == []
    await eng.stop()


async def test_a_lid_closed_over_nine_o_clock_only_delays_it(tmp_path: Path) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 12, 30)))
    ruling_at_lunch(m)
    lid = (uk(*THU, 17), uk(*FRI, 10))
    eng = await run(m, tmp_path, uk(*FRI, 12), lid_closed=lid)
    [(reason, at, tickers)] = await digests(eng)
    assert reason == "work_start" and tickers == ["GOOGL"]
    assert uk(*FRI, 10) <= at <= uk(*FRI, 10, 2)
    await eng.stop()


@pytest.mark.parametrize("news", [False, True])
async def test_a_wake_at_ten_with_nothing_deferred_sends_no_digest(
    tmp_path: Path, news: bool
) -> None:
    """Asleep inside one work window: a quiet row of that morning still waits [D-10]."""
    m = FakeMarket(FakeClock(uk(*THU, 9, 1)))
    if news:
        title = "Judge rules Google must share search data with rivals"
        say(m, "GOOGL", uk(*THU, 9, 5), *newsrooms(title, title))
    lid = (uk(*THU, 9, 30), uk(*THU, 10))
    eng = await run(m, tmp_path, uk(*THU, 12), lid_closed=lid)
    assert await digests(eng) == []
    assert len(await eng.store.alerts(limit=10)) == int(news)
    await eng.stop()
