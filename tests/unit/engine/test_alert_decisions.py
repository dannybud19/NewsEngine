"""Package P2a through the whole engine: dead prices, the work-start digest, the named cause.

Every behaviour is also run with a restart in the middle: one push, never two."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from newsengine.api.views import Views
from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.models import Alert, AlertKind, Cause, Direction, ReasonStatus
from newsengine.store.memory import InMemoryStore
from newsengine.summarise import FakeSummariser
from tests.fakes.market import FakeMarket, FakeNews, bus_events, engine_settings, make_engine, uk
from tests.unit.cluster.helpers import make_article

WED, THU, FRI = (2026, 12, 16), (2026, 12, 17), (2026, 12, 18)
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
    clock = FakeClock(uk(*THU, 9, 40))
    m = ThinMarket(clock)
    m.set_move("AAPL", uk(*THU, 9, 0), -1.2)
    m.quiet = (uk(*THU, 9, 10), uk(*THU, 10, 35))  # no pre-market trades yet
    say(m, "AAPL", uk(*THU, 10), *newsrooms(*EXIT))
    eng = await run(
        m,
        tmp_path,
        uk(*THU, 10, 50),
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
    eng = await run(m, tmp_path, uk(*THU, 15, 20))
    assert await eng.store.alerts(limit=10) == []
    await eng.stop()


# ------------------------------------------------------------------ work-start digest [O-82]
def quiet_ruling(m: FakeMarket) -> None:
    """Named and confirmed, but not a critical type, and the price is flat: a digest row."""
    title = "Judge rules Google must share search data with rivals"
    say(m, "GOOGL", uk(*THU, 16, 50), *newsrooms(title, title))


async def digests(eng: Any) -> list[tuple[str, datetime, list[str]]]:
    return [
        (e.payload["reason"], e.ts, [i["ticker"] for i in e.payload["items"]])
        for e in await bus_events(eng, "digest")
    ]


@pytest.mark.parametrize("restart", [None, (8, 59), (9, 5)])
async def test_a_quiet_row_of_the_day_is_in_the_next_digest_once(
    tmp_path: Path, restart: tuple[int, int] | None
) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 16, 45)))
    quiet_ruling(m)
    again = uk(*FRI, *restart) if restart else None
    lid = (uk(*THU, 17), uk(*FRI, 8, 50))
    eng = await run(m, tmp_path, uk(*FRI, 9, 30), lid_closed=lid, restart_at=again)
    [(reason, at, tickers)] = await digests(eng)
    assert reason == "work_start" and at == uk(*FRI, 9) and tickers == ["GOOGL"]
    assert await pushes(eng) == []
    await eng.stop()


async def test_a_lid_closed_over_nine_o_clock_only_delays_it(tmp_path: Path) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 16, 45)))
    quiet_ruling(m)
    lid = (uk(*THU, 17), uk(*FRI, 10))
    eng = await run(m, tmp_path, uk(*FRI, 10, 30), lid_closed=lid)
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
    eng = await run(m, tmp_path, uk(*THU, 10, 30), lid_closed=lid)
    assert await digests(eng) == []
    assert len(await eng.store.alerts(limit=10)) == int(news)
    await eng.stop()


# ------------------------------------------------------------------ the named cause [O-80, O-81]
OUTAGE = "Amazon Web Services outage disrupts major websites"
LISTICLE = "Should You Buy Amazon Stock Before 2027?"


async def last_words(eng: Any) -> list[Alert]:
    """The final text of each push, after updates. A crashed loop also shows no change."""
    assert all(c["restarts"] == 0 for c in eng.supervisor.status().values())
    final = {a.id: a for a in await pushes(eng)}
    for e in await bus_events(eng, "alert_updated"):
        if e.payload["id"] in final:
            final[e.payload["id"]] = Alert.model_validate(e.payload)
    return list(final.values())


@pytest.mark.parametrize(
    ("restart", "rows"), [((15, 14), True), ((15, 14), False), ((15, 25), True), ((15, 25), False)]
)
@pytest.mark.parametrize("news_at", [(15, 1), (15, 20)])
async def test_the_cause_is_named_once_across_a_restart(
    tmp_path: Path, news_at: tuple[int, int], restart: tuple[int, int], rows: bool
) -> None:
    """News before the fall or after it, and a restart after the push or after the update."""
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    m.set_move("AMZN", uk(*THU, 15, 5), -4.5)
    say(m, "AMZN", uk(*THU, *news_at), ("Reuters", OUTAGE))
    again = uk(*THU, *restart)
    eng = await run(m, tmp_path, uk(*THU, 15, 45), restart_at=again, keep_rows=rows)
    [a] = await last_words(eng)
    assert a.cause is Cause.POSSIBLE and a.reason == f"Possible cause (1 outlet): {OUTAGE}"
    assert a.dedupe_key.split("|")[2:4] == ["ladder:4", "down"]
    await eng.stop()


async def test_a_listicle_is_never_quoted_anywhere(tmp_path: Path) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    m.set_move("AMZN", uk(*THU, 15, 5), -4.5)
    say(m, "AMZN", uk(*THU, 15, 1), ("Fool", LISTICLE))
    say(m, "AAPL", uk(*THU, 15, 1), ("Fool", "Should You Buy Apple Stock Before 2027?"))
    eng = await run(m, tmp_path, uk(*THU, 15, 30))
    [a] = await last_words(eng)
    assert a.reason == "No clear cause yet." and a.cause is Cause.NONE and a.story_id
    assert eng.summary_service.primary.calls == 0  # nothing here for Claude to explain
    detail = await Views(eng).ticker_detail("AMZN")
    assert detail.why == a.reason
    quiet = await Views(eng).ticker_detail("AAPL")
    assert quiet.top_stories and quiet.why is None and quiet.why_source is None
    await eng.stop()


async def test_a_quiet_stock_quotes_its_best_story_first(tmp_path: Path) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    say(m, "AAPL", uk(*THU, 15), ("Reuters", "Apple downgraded to underweight at Barclays"))
    say(m, "AAPL", uk(*THU, 15, 10), ("TechCrunch", "Apple unveils new iPad"))
    say(m, "AAPL", uk(*THU, 15, 12), ("Fool", "Should You Buy Apple Stock Before 2027?"))
    eng = await run(m, tmp_path, uk(*THU, 15, 30))
    d = await Views(eng).ticker_detail("AAPL")
    assert d.why_source == "story" and "downgraded" in d.why
    assert d.top_stories[0].headline == d.why and len(d.top_stories) == 3
    await eng.stop()


@pytest.mark.parametrize("how", ["late", "sweeper", "no catalyst"])
async def test_the_grade_stays_in_front_of_claudes_sentence(tmp_path: Path, how: str) -> None:
    clock = FakeClock(uk(*THU, 14, 45))
    m = FakeMarket(clock)
    m.set_move("AMZN", uk(*THU, 15, 5), -4.5)
    say(m, "AMZN", uk(*THU, 15, 1), ("Reuters", OUTAGE))
    claude = FakeSummariser(
        "no_catalyst" if how == "no catalyst" else "ok", 20 if how == "late" else 0, clock
    )
    if how == "sweeper":
        claude.mode = "overloaded"
    eng = make_engine(clock, m, cfg=engine_settings(), summariser=claude)
    await eng.start()
    await clock.run_until(uk(*THU, 15, 12))
    if how == "sweeper":
        [first] = await pushes(eng)
        assert first.reason_status is ReasonStatus.UNSUMMARISED
    claude.mode = "ok" if how == "sweeper" else claude.mode
    await clock.run_until(uk(*THU, 15, 40))
    assert len(await pushes(eng)) == 1
    [a] = await last_words(eng)
    if how == "no catalyst":
        assert a.reason == "No clear cause yet." and a.cause is Cause.NONE
    else:
        assert a.reason_status is ReasonStatus.SUMMARISED
        assert a.reason == f"Possible cause (1 outlet): {OUTAGE}" and a.cause is Cause.POSSIBLE
    await eng.stop()


# ------------------------------------------------------------------ the direction shown
@pytest.mark.parametrize("restart", [False, True])
async def test_bad_news_after_a_good_morning_reads_as_a_fall(tmp_path: Path, restart: bool) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 15)))
    m.path("NVDA", [(uk(*THU, 14, 30), 3.4), (uk(*THU, 15, 14), 1.2)])
    say(m, "NVDA", uk(*THU, 15, 10), ("Reuters", "US bans Nvidia H30 chip sales to China"))
    again = uk(*THU, 15, 20) if restart else None
    eng = await run(m, tmp_path, uk(*THU, 15, 45), restart_at=again)
    [a] = await pushes(eng)
    assert "-2.1% since the news (+1.2% today)" in eng.composer.message(a)
    assert a.direction is Direction.UP  # stored as before: only the words lead with the fall
    await eng.stop()


# ------------------------------------------------------------------ the lid shut in work hours
async def test_critical_news_missed_with_the_lid_shut_stands_out(tmp_path: Path) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 9, 30)))
    say(m, "AAPL", uk(*THU, 10), *newsrooms(*EXIT))
    title = "Judge rules Google must share search data with rivals"
    say(m, "GOOGL", uk(*THU, 10, 5), *newsrooms(title, title))
    lid = (uk(*THU, 9, 40), uk(*THU, 11, 30))
    again = uk(*THU, 11, 40)
    eng = await run(m, tmp_path, uk(*THU, 12), lid_closed=lid, restart_at=again)
    [event] = await bus_events(eng, "digest")
    assert event.payload["reason"] == "wake"
    assert {i["ticker"]: i["critical"] for i in event.payload["items"]} == {
        "AAPL": True,
        "GOOGL": False,
    }
    assert await pushes(eng) == []  # found late: never a live push [D-10]
    await eng.stop()


# ------------------------------------------------------------------ price alerts on hold
async def test_health_says_price_alerts_are_on_hold_and_why(tmp_path: Path) -> None:
    clock = FakeClock(uk(*THU, 15))
    m = FakeMarket(clock)
    # Finnhub alone gives an undated close: price-only alerts wait for a dated one [O-50]
    cfg = engine_settings(providers={"price": {"chain": ["finnhub"]}})
    eng = make_engine(clock, m, cfg=cfg)
    before = eng._price_alerts(clock.now())
    assert before["on_hold"] and "also need a first price" in before["why"]
    await eng.start()
    await clock.run_until(uk(*THU, 15, 5))
    hold = (await eng.health())["price_alerts"]
    assert hold["on_hold"] and len(hold["tickers"]) == 5
    assert hold["why"] == (
        "Price alerts on hold: previous close not confirmed yet. News alerts still work."
    )
    await eng.stop()

    ok = make_engine(clock, m)
    await ok.start()
    await clock.run_until(uk(*THU, 15, 10))
    assert (await ok.health())["price_alerts"] == {"on_hold": False, "why": None, "tickers": {}}
    await ok.stop()


# ------------------------------------------------------------------ news inside a selloff [O-85]
def selloff(m: FakeMarket) -> None:
    for sym in ("NVDA", "MSFT", "GOOGL", "AAPL"):
        m.set_move(sym, uk(*THU, 15), -4.3)


@pytest.mark.parametrize("rows", [True, False])
@pytest.mark.parametrize("restart", [None, (15, 30), (15, 50)])
async def test_a_ceo_exit_during_a_selloff_is_one_push_of_its_own(
    tmp_path: Path, restart: tuple[int, int] | None, rows: bool
) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    selloff(m)
    m.set_move("AAPL", uk(*THU, 15, 45), -6.5)  # more of the same: still the same news
    say(m, "AAPL", uk(*THU, 15, 40), *newsrooms(*EXIT))
    again = uk(*THU, *restart) if restart else None
    eng = await run(m, tmp_path, uk(*THU, 16, 20), restart_at=again, keep_rows=rows)
    group, own = await pushes(eng)
    assert group.kind is AlertKind.MARKET_WIDE and "Cook" not in group.reason
    assert own.kind is AlertKind.CRITICAL_NEWS and own.tickers == ["AAPL"] and "Cook" in own.reason
    await eng.stop()


@pytest.mark.parametrize("restart", [None, (15, 50)])
async def test_other_company_news_during_a_selloff_waits_for_the_digest(
    tmp_path: Path, restart: tuple[int, int] | None
) -> None:
    """Heavy but not critical, and the stock falls 1.5% further: a digest row, not a push."""
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    selloff(m)
    title = "Apple misses quarterly profit estimates as iPhone sales slow"
    say(m, "AAPL", uk(*THU, 15, 40), *newsrooms(title, "Apple quarterly profit misses estimates"))
    m.set_move("AAPL", uk(*THU, 15, 43), -6.4)
    again = uk(*THU, *restart) if restart else None
    lid = (uk(*THU, 16, 20), uk(*FRI, 8, 50))
    if again:
        eng = await run(m, tmp_path, uk(*THU, 16, 20), restart_at=again)
    else:
        eng = await run(m, tmp_path, uk(*FRI, 9, 5), lid_closed=lid)
        [item] = [
            i for e in await bus_events(eng, "digest") for i in e.payload["items"] if i["story_id"]
        ]
        assert item["ticker"] == "AAPL" and "profit" in item["headline"]
    [group] = await pushes(eng)
    assert group.kind is AlertKind.MARKET_WIDE
    held = await bus_events(eng, "alert_deferred")
    assert [e.payload["story_id"] is not None for e in held] == [True]
    await eng.stop()


# ------------------------------------------------------------------ a better cause later [O-81]
FINE = "Amazon hit by $5 billion FTC antitrust fine"


@pytest.mark.parametrize("restart", [None, (15, 20), (15, 40)])
@pytest.mark.parametrize("rooms", [1, 2])
async def test_the_real_cause_replaces_a_listicle_without_a_second_push(
    tmp_path: Path, rooms: int, restart: tuple[int, int] | None
) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    m.set_move("AMZN", uk(*THU, 15, 5), -4.5)
    say(m, "AMZN", uk(*THU, 15, 12), ("Fool", LISTICLE))
    say(m, "AMZN", uk(*THU, 15, 30), *newsrooms(FINE, FINE)[:rooms])
    again = uk(*THU, *restart) if restart else None
    eng = await run(m, tmp_path, uk(*THU, 16, 15), restart_at=again)
    [a] = await last_words(eng)
    assert FINE in a.reason and a.cause is not Cause.NONE and a.ladder_level == 4
    texts = [e.payload["reason"] for e in await bus_events(eng, "alert_updated")]
    assert len(texts) == len(set(texts)) <= 3  # it never flaps
    [row] = [r for r in await eng.store.alerts(limit=10) if r.ladder_level == 4]
    assert row.story_id == a.story_id and row.reason == a.reason
    await eng.stop()


@pytest.mark.parametrize("restart", [None, (15, 25)])
async def test_a_ceo_exit_after_the_step_changes_the_words_only(
    tmp_path: Path, restart: tuple[int, int] | None
) -> None:
    """One push per move [O-15], also when the news is critical and gets confirmed."""
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    m.set_move("AAPL", uk(*THU, 15, 5), -4.5)
    say(m, "AAPL", uk(*THU, 15, 1), ("Fool", "Should You Buy Apple Stock Before 2027?"))
    say(m, "AAPL", uk(*THU, 15, 20), *newsrooms(*EXIT))
    again = uk(*THU, *restart) if restart else None
    eng = await run(m, tmp_path, uk(*THU, 16, 30), restart_at=again)
    [a] = await last_words(eng)
    assert a.cause is Cause.LIKELY and a.reason.startswith("Likely cause: ") and "Cook" in a.reason
    await eng.stop()


@pytest.mark.parametrize("delay", [0, 20])
async def test_a_story_claude_rejects_stays_replaceable(tmp_path: Path, delay: int) -> None:
    clock = FakeClock(uk(*THU, 14, 45))
    m = FakeMarket(clock)
    m.set_move("AMZN", uk(*THU, 15, 5), -4.5)
    say(m, "AMZN", uk(*THU, 15, 1), ("Reuters", OUTAGE))
    say(m, "AMZN", uk(*THU, 15, 30), ("CNBC", "Amazon downgraded to underweight at Barclays"))
    claude = FakeSummariser("no_catalyst", delay, clock)
    eng = make_engine(clock, m, cfg=engine_settings(), summariser=claude)
    await eng.start()
    await clock.run_until(uk(*THU, 15, 25))
    [a] = await last_words(eng)
    assert a.reason == "No clear cause yet." and a.cause is Cause.NONE
    claude.mode = "ok"
    await clock.run_until(uk(*THU, 16))
    [a] = await last_words(eng)
    assert a.reason.startswith("Possible cause (1 outlet): Amazon downgraded")
    await eng.stop()


async def test_a_late_summary_never_brings_the_replaced_story_back(tmp_path: Path) -> None:
    clock = FakeClock(uk(*THU, 14, 45))
    m = FakeMarket(clock)
    m.set_move("AAPL", uk(*THU, 15, 5), -4.5)
    say(m, "AAPL", uk(*THU, 15, 1), ("Reuters", "Apple downgraded to underweight at Barclays"))
    claude = FakeSummariser("ok", 18, clock)
    eng = make_engine(clock, m, cfg=engine_settings(), summariser=claude)
    await eng.start()
    while not await pushes(eng):
        await clock.run_until(clock.now() + timedelta(seconds=5))
    exits = zip(("reuters", "bloomberg"), EXIT, strict=True)
    news = [make_article(title, "AAPL", clock.now(), outlet=o) for o, title in exits]
    task = asyncio.ensure_future(eng.on_news(news))  # the summary of the first is still running
    await clock.run_until(clock.now() + timedelta(minutes=2))
    await task
    [a] = await last_words(eng)
    assert a.cause is Cause.LIKELY and "Cook" in a.reason
    updates = [e.payload["reason"] for e in await bus_events(eng, "alert_updated")]
    assert updates and not any("downgraded" in reason for reason in updates)
    await eng.stop()


# ------------------------------------------------------------------ nothing vanishes, continued
@pytest.mark.parametrize("dead", [True, False])
async def test_a_fall_held_back_after_the_news_push_is_in_the_digest(
    tmp_path: Path, dead: bool
) -> None:
    """The CEO exit is pushed first; the -5.2% step then falls in the 60 min cooldown."""
    m = ThinMarket(FakeClock(uk(*THU, 9, 40)))
    if dead:
        m.quiet = (uk(*THU, 9, 10), uk(*THU, 10, 35))
    m.set_move("AAPL", uk(*THU, 10, 20), -5.2)
    say(m, "AAPL", uk(*THU, 10), *newsrooms(*EXIT))
    lid = (uk(*THU, 11), uk(*FRI, 8, 50))
    eng = await run(m, tmp_path, uk(*FRI, 9, 5), lid_closed=lid)
    [push] = await pushes(eng)
    assert push.kind is AlertKind.CRITICAL_NEWS and push.price_stale is dead
    items = [i for e in await bus_events(eng, "digest") for i in e.payload["items"]]
    [item] = [i for i in items if i["ticker"] == "AAPL"]
    assert item["move_pct"] == pytest.approx(-5.2)
    await eng.stop()


@pytest.mark.parametrize("listicle", [False, True])
async def test_after_an_overnight_miss_a_listicle_changes_nothing(
    tmp_path: Path, listicle: bool
) -> None:
    """The story was in the 09:00 digest, so by O-63 the -5.5% is silent, with or without a
    listicle, and the 7% step pushes with the real cause."""
    m = FakeMarket(FakeClock(uk(*WED, 20, 50)))
    title = "Amazon misses quarterly profit estimates as AWS growth slows"
    say(m, "AMZN", uk(*WED, 21, 2), *newsrooms(title, "Amazon quarterly profit misses estimates"))
    if listicle:
        say(m, "AMZN", uk(*THU, 9, 2), ("Fool", LISTICLE))
    m.path("AMZN", [(uk(*THU, 9, 8), -5.5), (uk(*THU, 9, 30), -7.5)])
    lid = (uk(*WED, 21, 20), uk(*THU, 8, 50))
    eng = await run(m, tmp_path, uk(*THU, 9, 50), lid_closed=lid)
    [a] = await pushes(eng)
    assert a.move_pct == pytest.approx(-7.5)
    assert a.cause is Cause.LIKELY and "misses" in a.reason
    await eng.stop()


# ------------------------------------------------------------------ rulings O-97 and O-98
@pytest.mark.parametrize("restart", [None, (15, 14), (15, 40)])
@pytest.mark.parametrize("back", [False, True])
async def test_a_story_confirmed_later_gets_a_new_label_once(
    tmp_path: Path, back: bool, restart: tuple[int, int] | None
) -> None:
    """``back``: the price has already recovered, so no new step carries the label."""
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    m.set_move("AAPL", uk(*THU, 15, 5), -4.5)
    if back:
        m.set_move("AAPL", uk(*THU, 15, 16), -3.4)
    for i, room in enumerate(newsrooms(EXIT[0], EXIT[1], "Apple CEO Tim Cook to step down")):
        say(m, "AAPL", uk(*THU, 15, 1 + 19 * i), room)
    again = uk(*THU, *restart) if restart else None
    eng = await run(m, tmp_path, uk(*THU, 16, 15), restart_at=again)
    [first] = await pushes(eng)
    assert first.reason.startswith("Possible cause (1 outlet): ") and first.unconfirmed
    updates = [Alert.model_validate(e.payload) for e in await bus_events(eng, "alert_updated")]
    assert [(u.id, u.cause) for u in updates] == [(first.id, Cause.LIKELY)]
    assert updates[0].reason.startswith("Likely cause: ") and not updates[0].unconfirmed
    assert updates[0].dedupe_key == first.dedupe_key
    await eng.stop()


@pytest.mark.parametrize("restart", [None, (15, 50)])
async def test_quiet_company_news_during_a_selloff_is_in_the_digest_once(
    tmp_path: Path, restart: tuple[int, int] | None
) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    selloff(m)
    title = "Apple hit with $8 billion EU antitrust fine"
    say(m, "AAPL", uk(*THU, 15, 40), *newsrooms(title, title))
    if restart:
        eng = await run(m, tmp_path, uk(*THU, 16, 20), restart_at=uk(*THU, *restart))
        rows = [a for a in await eng.store.alerts(limit=20) if a.kind is not AlertKind.MARKET_WIDE]
        assert len([a for a in rows if a.story_id]) == 1
    else:
        lid = (uk(*THU, 16, 20), uk(*FRI, 8, 50))
        eng = await run(m, tmp_path, uk(*FRI, 9, 5), lid_closed=lid)
        items = [i for e in await bus_events(eng, "digest") for i in e.payload["items"]]
        assert [i["headline"] for i in items if i["story_id"]] == [title]
    [group] = await pushes(eng)
    assert group.kind is AlertKind.MARKET_WIDE
    await eng.stop()


# ------------------------------------------------------------------ final review, 24 Dec
CLOUD = ("Microsoft cuts Azure revenue forecast", "Microsoft lowers its outlook for Azure revenue")
POWER = "Microsoft signs 15-year power purchase deal"


@pytest.mark.parametrize("other", [POWER, "Microsoft downgraded to underweight at Barclays", None])
@pytest.mark.parametrize("restart", [None, (13, 10)])
async def test_friday_a_told_fall_never_pops_up_again(
    tmp_path: Path, other: str | None, restart: tuple[int, int] | None
) -> None:
    """Thu 21:05 the forecast falls and MSFT with it; Fri 08:50 the digest says so. At 13:26 a
    small story comes out: no pop-up. The 7% step pushes, with the forecast as its cause."""
    m = FakeMarket(FakeClock(uk(*THU, 20, 50)))
    say(m, "MSFT", uk(*THU, 21, 5), *newsrooms(*CLOUD))
    m.path("MSFT", [(uk(*THU, 21, 8), -4.7), (uk(*THU, 21, 20), -6.2), (uk(*FRI, 13), -6.5)])
    if other:
        say(m, "MSFT", uk(*FRI, 13, 26), ("Reuters", other))
    m.set_move("MSFT", uk(*FRI, 14, 32), -7.3)
    lid = (uk(*THU, 21, 40), uk(*FRI, 12, 50))
    again = uk(*FRI, *restart) if restart else None
    eng = await run(m, tmp_path, uk(*FRI, 14, 50), lid_closed=lid, restart_at=again)
    [a] = await pushes(eng)
    assert a.created_at >= uk(*FRI, 14, 32) and a.move_pct == pytest.approx(-7.3)
    assert a.cause is Cause.LIKELY and "Azure" in a.reason
    items = [i for e in await bus_events(eng, "digest") for i in e.payload["items"]]
    assert {i["ticker"] for i in items} == {"MSFT"}
    assert not any("No clear news" in i["one_line"] for i in items)
    await eng.stop()


async def test_a_quiet_price_row_names_the_open_story(tmp_path: Path) -> None:
    m = FakeMarket(FakeClock(uk(*THU, 14, 45)))
    say(m, "NVDA", uk(*THU, 15), ("Reuters", "US bans Nvidia H30 chip sales to China"))
    m.set_move("NVDA", uk(*THU, 14, 50), -1.6)
    m.set_move("NVDA", uk(*THU, 15, 5), -2.8)
    eng = await run(m, tmp_path, uk(*THU, 15, 30))
    [row] = [a for a in await eng.store.alerts(limit=10) if a.ladder_level == 0]
    assert row.kind is AlertKind.PRICE_ONLY and row.story_id is None
    assert row.cause is Cause.POSSIBLE and row.reason.startswith(
        "Possible cause (1 outlet): US bans"
    )
    await eng.stop()


async def test_a_step_with_a_story_waits_for_a_confirmed_close(tmp_path: Path) -> None:
    """Finnhub alone never dates its close. News of a CEO exit still passes."""
    clock = FakeClock(uk(*THU, 14, 50))
    m = FakeMarket(clock)
    say(m, "GOOGL", uk(*THU, 15), ("Reuters", "Google downgraded to underweight at Barclays"))
    m.set_move("GOOGL", uk(*THU, 15, 2), -4.9)
    say(m, "AAPL", uk(*THU, 15, 5), *newsrooms(*EXIT))
    cfg = engine_settings(providers={"price": {"chain": ["finnhub"]}})
    eng = make_engine(clock, m, cfg=cfg)
    await eng.start()
    await clock.run_until(uk(*THU, 15, 30))
    [a] = await pushes(eng)
    assert a.tickers == ["AAPL"] and a.kind is AlertKind.CRITICAL_NEWS
    await eng.stop()


@pytest.mark.parametrize("other", [POWER, None])
@pytest.mark.parametrize("restart", [None, (13, 10)])
async def test_a_told_fall_without_news_does_not_pop_up_with_a_new_story(
    tmp_path: Path, other: str | None, restart: tuple[int, int] | None
) -> None:
    """The digest told the move itself, so the story that comes later changes nothing."""
    m = FakeMarket(FakeClock(uk(*THU, 20, 50)))
    m.path("MSFT", [(uk(*THU, 21, 8), -4.7), (uk(*FRI, 13), -5.0), (uk(*FRI, 14, 32), -7.3)])
    if other:
        say(m, "MSFT", uk(*FRI, 13, 26), ("Reuters", other))
    lid = (uk(*THU, 21, 40), uk(*FRI, 12, 50))
    again = uk(*FRI, *restart) if restart else None
    eng = await run(m, tmp_path, uk(*FRI, 14, 50), lid_closed=lid, restart_at=again)
    [a] = await pushes(eng)
    assert a.created_at >= uk(*FRI, 14, 32) and a.move_pct == pytest.approx(-7.3)
    await eng.stop()
