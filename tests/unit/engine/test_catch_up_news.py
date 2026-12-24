"""Catch-up after a sleep: SEC filings, late sources, the wake race, a full disk [O-87].

SEC is served by both real paths: the market-wide feed (newest 100 filings only) and each
company's submissions JSON, which gives the same filing a different link.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from newsengine.bus.log import MemoryEventLog, SqliteEventLog
from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from tests.fakes.market import FakeMarket, FakeNews, bus_events, engine_settings, et, make_engine

WED, THU = (2026, 12, 16), (2026, 12, 17)
NVDA_CIK = "0001045810"
ACC = "0001045810-26-000001"
CFG: dict[str, Any] = {
    "providers": {"news": {"primaries": ["edgar"]}},
    "sec_user_agent": "Test Runner test@example.org",
}


class SecMarket(FakeMarket):
    """FakeMarket plus the SEC: NVDA's own 8-Ks and ``others`` later filings, 40 s apart."""

    def __init__(self, clock: FakeClock, filed: datetime, items: str, others: int = 0) -> None:
        super().__init__(clock)
        self.filed, self.items, self.others = filed, items, others
        self.stamp = filed  # the time SEC claims
        self.sec_down: tuple[datetime, datetime] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        host, now = request.url.host, self.clock.now()
        if not host.endswith("sec.gov"):
            return super().handle(request)
        if self.sec_down and self.sec_down[0] <= now < self.sec_down[1]:
            return httpx.Response(503)
        out = now >= self.filed
        if host == "data.sec.gov":
            mine = NVDA_CIK in request.url.path and out
            row = {
                "accessionNumber": ACC,
                "acceptanceDateTime": self.stamp.isoformat(),
                "form": "8-K",
                "items": self.items,
                "primaryDocument": "nvda.htm",
            }
            recent = {k: [v] if mine else [] for k, v in row.items()}
            return httpx.Response(200, json={"name": "NVIDIA CORP", "filings": {"recent": recent}})
        rows = []
        if request.url.params["type"] == "8-K":
            if out:
                rows.append((self.filed, self._entry(ACC, "NVIDIA CORP", NVDA_CIK, self.stamp)))
            for k in range(self.others):
                at = self.filed + timedelta(seconds=40 * (k + 1))
                if at <= now:
                    acc = f"0000999999-26-{k:06d}"
                    rows.append((at, self._entry(acc, "ACME CORP", "0000999999", at)))
        newest = sorted(rows, key=lambda r: r[0], reverse=True)[: int(request.url.params["count"])]
        body = "".join(e for _, e in newest)
        return httpx.Response(
            200,
            content=(
                '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>x</title>'
                f"<id>x</id><updated>{now.isoformat()}</updated>{body}</feed>"
            ).encode(),
        )

    def _entry(self, acc: str, name: str, cik: str, at: datetime) -> str:
        items = "&lt;br&gt;".join(f"Item {c}: x" for c in self.items.split(","))
        return (
            f"<entry><title>8-K - {name} ({cik}) (Filer)</title>"
            f'<link rel="alternate" href="https://www.sec.gov/Archives/{acc}-index.htm"/>'
            f'<summary type="html">{items}</summary><updated>{at.isoformat()}</updated>'
            f"<id>urn:tag:sec.gov,2008:accession-number={acc}</id></entry>"
        )


async def _overnight(
    others: int,
    *,
    sec_down_min: int = 0,
    stamp: datetime | None = None,
    wake: datetime | None = None,
) -> tuple[Any, list[Any]]:
    """Awake until 16:00 ET, NVDA files its results at 16:05, the lid opens at 04:00 ET
    (09:00 UK). Returns the stopped engine and every digest item about NVDA."""
    clock = FakeClock(et(*WED, 15, 0))
    market = SecMarket(clock, et(*WED, 16, 5), "2.02,9.01", others)
    market.stamp = stamp or market.filed
    wake = wake or et(*THU, 4, 0)
    if sec_down_min:
        market.sec_down = (wake, wake + timedelta(minutes=sec_down_min))
    eng = make_engine(clock, market, cfg=engine_settings(**CFG))
    await eng.start()
    await clock.run_until(et(*WED, 16, 0))
    clock.advance((wake - clock.now()).total_seconds(), sleep_gap=True)
    await clock.run_until(wake + timedelta(hours=2))
    digests = await bus_events(eng, "digest")
    items = [i for d in digests for i in d.payload["items"] if i["ticker"] == "NVDA"]
    await eng.stop()
    return eng, items


# others=300: pushed out of the market-wide feed. others=3: both SEC paths serve it.
@pytest.mark.parametrize("others", [300, 3])
async def test_filing_made_during_the_sleep_is_in_the_wake_digest_once(others: int) -> None:
    eng, items = await _overnight(others)
    assert [i["headline"] for i in items] == ["NVIDIA CORP files 8-K: financial results"]
    assert await bus_events(eng, "alert") == []
    [article] = await eng.store.recent_articles("NVDA", et(*WED, 0))
    assert article.provider_ids == [f"edgar:{ACC}"]
    assert article.published_at == et(*WED, 16, 5)


async def test_filing_with_a_time_in_the_future_is_kept() -> None:
    """SEC says 20:05 for a filing made at 16:05; the lid opens at 16:40."""
    eng, items = await _overnight(300, stamp=et(*WED, 20, 5), wake=et(*WED, 16, 40))
    assert len(items) == 1
    assert await bus_events(eng, "alert") == []


async def test_source_down_at_the_wake_reaches_the_digest_not_a_push() -> None:
    """SEC answers 503 for the first 10 minutes: the catch-up goes on without it, and what it
    says later about the night is still a digest item, never a live push [D-10]."""
    eng, items = await _overnight(300, sec_down_min=10)
    assert "news:edgar:TransientError" in eng.last_backfill.errors
    assert len(items) == 1
    assert await bus_events(eng, "alert", "alert_deferred") == []


class NewsDown(FakeMarket):
    """Finnhub's company news answers 503 in the ``bad`` window; its quotes go on. Two big
    newsrooms report on NVDA at 18:00 ET: read live, that is a push."""

    bad = (et(*THU, 0), et(*THU, 0))

    def __init__(self, clock: FakeClock) -> None:
        super().__init__(clock)
        for i, (source, title) in enumerate(
            (
                ("Reuters", "US bans Nvidia chip exports to China"),
                ("Bloomberg", "US bans exports of Nvidia chips to China"),
            )
        ):
            url = f"https://www.{source.lower()}.com/ban"
            self.add_news(FakeNews("NVDA", et(*WED, 18, 0, 20 * i), title, url, source, id=7 + i))

    def handle(self, request: httpx.Request) -> httpx.Response:
        if "company-news" in request.url.path and self.bad[0] <= self.clock.now() < self.bad[1]:
            return httpx.Response(503)
        return super().handle(request)


async def _nvda(eng: Any) -> tuple[int, int]:
    """(digest items, pushes) about NVDA."""
    digests = await bus_events(eng, "digest")
    items = [i for d in digests for i in d.payload["items"] if i["ticker"] == "NVDA"]
    return len(items), len(await bus_events(eng, "alert", "alert_deferred"))


async def test_source_down_at_a_short_wake_is_read_at_the_next_one() -> None:
    """The lid opens for a minute at 01:00 with the news source down, and again at 04:10. The
    evening's story is far behind the last price poll by then, but it is still owed."""
    clock = FakeClock(et(*WED, 14, 0))
    market = NewsDown(clock)
    market.bad = (et(*THU, 1, 0), et(*THU, 1, 2))
    eng = make_engine(clock, market)
    await eng.start()
    for shut, wake in ((et(*WED, 16, 0), et(*THU, 1, 0)), (et(*THU, 1, 1), et(*THU, 4, 10))):
        await clock.run_until(shut)
        clock.advance((wake - clock.now()).total_seconds(), sleep_gap=True)
    await clock.run_until(et(*THU, 6, 0))
    assert await _nvda(eng) == (1, 0)
    await eng.stop()


async def test_quick_restart_remembers_what_a_source_owes(tmp_path: Path) -> None:
    """The news source is down at 04:10. A restart at 04:14, too soon for a catch-up of its
    own, must not turn the evening's story into a push once the source is back."""
    runs = [
        (et(*WED, 14, 0), et(*WED, 16, 0)),
        (et(*THU, 4, 10), et(*THU, 4, 13)),
        (et(*THU, 4, 14), et(*THU, 6, 0)),
    ]
    for start, end in runs:
        clock = FakeClock(start)
        market = NewsDown(clock)
        market.bad = (et(*THU, 4, 10), et(*THU, 4, 20))
        db = LocalDB(tmp_path / "local.sqlite3")
        log = SqliteEventLog(db)
        eng = make_engine(clock, market, state_dir=tmp_path, localdb=db, event_log=log)
        await eng.start()
        await clock.run_until(end)
        assert (eng.last_backfill is None) == (start != runs[1][0])
        seen = await _nvda(eng)
        await eng.stop()
    assert seen == (1, 0)  # the event log holds all three runs


async def test_new_director_does_not_push() -> None:
    clock = FakeClock(et(*WED, 9, 30))
    market = SecMarket(clock, et(*WED, 10, 0), "5.02")
    eng = make_engine(clock, market, cfg=engine_settings(**CFG))
    await eng.start()
    await clock.run_until(et(*WED, 12, 30))
    [article] = await eng.store.recent_articles("NVDA", et(*WED, 0))
    assert article.title == (
        "NVIDIA CORP files 8-K: change to directors, senior officers or their pay"
    )
    assert await bus_events(eng, "alert") == []
    await eng.stop()


async def test_live_filing_with_a_time_in_the_future_is_kept() -> None:
    clock = FakeClock(et(*WED, 9, 30))
    market = SecMarket(clock, et(*WED, 10, 0), "2.02,9.01")
    market.stamp = et(*WED, 14, 0)
    eng = make_engine(clock, market, cfg=engine_settings(**CFG))
    await eng.start()
    await clock.run_until(et(*WED, 10, 30))
    [article] = await eng.store.recent_articles("NVDA", et(*WED, 0))
    assert et(*WED, 10, 0) <= article.published_at <= et(*WED, 10, 2)
    await eng.stop()


async def test_live_polls_never_read_a_gap_that_failed_to_backfill() -> None:
    """The catch-up fails for good. News from 10 minutes before the wake is inside the live
    overlap, but it belongs to the gap: it must not come out as live news."""
    clock = FakeClock(et(*WED, 9, 30))
    market = FakeMarket(clock)
    eng = make_engine(clock, market)

    async def broken(*args: object, **kw: object) -> object:
        raise RuntimeError("replay bug")

    eng.backfiller.run = broken
    await eng.start()
    await clock.run_until(et(*WED, 9, 40))
    wake = et(*WED, 12, 40)
    for at, name in ((wake - timedelta(minutes=10), "gap"), (wake + timedelta(minutes=20), "new")):
        title = f"Nvidia to acquire {name.title()} Robotics for $40 billion"
        market.add_news(FakeNews("NVDA", at, title, f"https://reuters.com/{name}", "Reuters"))
    clock.advance(3 * 3600, sleep_gap=True)
    await clock.run_until(wake + timedelta(hours=1))
    got = await eng.store.recent_articles("NVDA", et(*WED, 0))
    assert [a.title for a in got] == ["Nvidia to acquire New Robotics for $40 billion"]
    await eng.stop()


async def test_price_poll_while_the_wake_is_published_does_not_skip_the_catch_up() -> None:
    """B5: writing the wake event can take a while; a price poll in between must wait."""

    class SlowLog(MemoryEventLog):
        async def append(self, *args: Any, **kw: Any) -> Any:
            for _ in range(50):
                await asyncio.sleep(0)
            return await super().append(*args, **kw)

    clock = FakeClock(et(*WED, 9, 30))
    market = FakeMarket(clock)
    eng = make_engine(clock, market, event_log=SlowLog())
    await eng.start()
    await clock.run_until(et(*WED, 9, 40))
    clock.advance(3600, sleep_gap=True)
    waking = asyncio.create_task(eng.heartbeat.check())
    await asyncio.sleep(0)
    assert eng.catch_up_blocking  # asked for before the event is written
    await waking
    await clock.run_until(clock.now() + timedelta(minutes=3))
    assert eng.last_backfill is not None
    await eng.stop()


async def test_full_disk_for_the_call_counter_does_not_stop_prices() -> None:
    clock = FakeClock(et(*WED, 9, 30))
    market = FakeMarket(clock)
    market.set_move("AMZN", et(*WED, 10, 0), -4.5)
    eng = make_engine(clock, market)
    real = eng.localdb.execute_sync

    def full(sql: str, params: Any = ()) -> int:
        if "quota" in sql:
            raise sqlite3.OperationalError("database or disk is full")
        return int(real(sql, params))

    eng.localdb.execute_sync = full
    await eng.start()
    await clock.run_until(et(*WED, 10, 10))
    assert len(await bus_events(eng, "alert")) == 1
    assert eng.quotas["finnhub"].used > 0  # still counted, in memory
    assert all(s.consecutive_failures == 0 for s in eng.price_chain.status())
    await eng.stop()


# ---------------------------------------------------------------- a CEO exit over the weekend
FRI, SAT, SUN, MON = (2026, 12, 18), (2026, 12, 19), (2026, 12, 20), (2026, 12, 21)


class WeekendMarket(FakeMarket):
    """A CEO exit in two big newsrooms. ``asleep``: the lid is shut while the first news
    request after ``shut`` is on its way. ``no_bars``: nobody has the price history."""

    def __init__(self, clock: FakeClock, at: datetime) -> None:
        super().__init__(clock)
        self.shut: datetime | None = None
        self.opens: datetime | None = None
        self.no_bars = False
        for k, (outlet, title) in enumerate(
            (
                ("Reuters", "Apple CEO Tim Cook to step down in January"),
                ("Bloomberg", "Tim Cook steps down as Apple CEO"),
            )
        ):
            url = f"https://www.{outlet.lower()}.com/{k}"
            self.add_news(FakeNews("AAPL", at + timedelta(minutes=k), title, url, outlet))

    def handle(self, request: httpx.Request) -> httpx.Response:
        now = self.clock.now()
        path = request.url.path
        if self.no_bars and path.endswith("/bars"):
            return httpx.Response(500)
        if self.shut and self.opens and now >= self.shut and path.endswith("/company-news"):
            self.shut = None
            assert isinstance(self.clock, FakeClock)
            self.clock.advance((self.opens - now).total_seconds(), sleep_gap=True)
            raise httpx.ReadTimeout("dead connection", request=request)  # and it is retried
        return super().handle(request)


async def _told(eng: Any) -> tuple[int, int]:
    """(pushes, digest items) about Apple."""
    digests = await bus_events(eng, "digest")
    items = [i for d in digests for i in d.payload["items"] if i["ticker"] == "AAPL"]
    return len(await bus_events(eng, "alert")), len(items)


async def test_weekend_news_is_told_when_no_close_is_known_yet() -> None:
    """Friday's close was missed and the price history does not answer: on Monday there is no
    close to measure from until the first quote. The story is a day old, so the sweeper closes
    it before that quote."""
    clock = FakeClock(et(*FRI, 11, 0))
    market = WeekendMarket(clock, et(*SUN, 2, 50))
    market.no_bars = True
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(*FRI, 12, 30))
    wake = et(*MON, 3, 50)  # 08:50 UK
    clock.advance((wake - clock.now()).total_seconds(), sleep_gap=True)
    await clock.run_until(wake + timedelta(hours=2))
    assert await _told(eng) == (0, 1)
    await eng.stop()


@pytest.mark.parametrize("opens", [et(*MON, 3, 50), et(*MON, 4, 20)])
async def test_a_news_poll_that_slept_with_the_laptop_never_pushes(opens: datetime) -> None:
    clock = FakeClock(et(*FRI, 11, 0))
    market = WeekendMarket(clock, et(*SAT, 9, 0))
    market.shut, market.opens = et(*FRI, 12, 30), opens
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(*FRI, 12, 40))  # the lid shuts inside this stretch
    assert market.shut is None
    await clock.run_until(opens + timedelta(hours=2))
    assert await _told(eng) == (0, 1)
    await eng.stop()


async def test_a_digest_check_before_the_catch_up_does_not_hide_saturday() -> None:
    """The lid opens after 09:00 UK and the digest loop gets there before the catch-up: it
    finds nothing and moves the digest marker to now. Saturday is still told."""
    clock = FakeClock(et(*FRI, 11, 0))
    market = WeekendMarket(clock, et(*SAT, 9, 0))
    del market.news[1]  # one newsroom: a digest story, which nothing pushes later
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(*FRI, 12, 30))
    wake = et(*MON, 4, 20)  # 09:20 UK
    clock.advance((wake - clock.now()).total_seconds(), sleep_gap=True)
    assert await eng.digest_if_due(clock.now()) is None
    await clock.run_until(wake + timedelta(hours=2))
    assert await _told(eng) == (0, 1)
    await eng.stop()
