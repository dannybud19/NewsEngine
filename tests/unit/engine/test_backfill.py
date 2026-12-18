"""Wake backfill: the gap goes to the digest, never to a live push (P8a) [D-10, O-09, O-41]."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import parse_qs

import pytest

from newsengine.clock import FakeClock
from newsengine.models import AlertKind, BreakerState, ReferenceType, Tier
from tests.fakes.market import FakeMarket, FakeNews, bus_events, engine_settings, et, make_engine

START = et(2026, 12, 16, 9, 30)  # 14:30 UK, inside the work window


async def _run_with_sleep(
    market_moves: list[tuple[int, int, float]],
    *,
    awake_until: tuple[int, int],
    sleep_h: float,
    after_wake_min: int = 5,
) -> tuple[FakeClock, FakeMarket, object]:
    clock = FakeClock(START)
    market = FakeMarket(clock)
    for hh, mm, move in market_moves:
        market.set_move("NVDA", et(2026, 12, 16, hh, mm), move)
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(2026, 12, 16, *awake_until))
    clock.advance(sleep_h * 3600, sleep_gap=True)  # lid closed
    await clock.run_until(clock.now() + timedelta(minutes=after_wake_min))
    return clock, market, eng


@pytest.mark.parametrize("day", [(2026, 3, 18), (2026, 10, 28), (2026, 12, 16)])
@pytest.mark.parametrize("second", [4.5, -4.5, 8.0])
async def test_wake_preserves_both_sides_of_bell(day, second: float) -> None:
    clock = FakeClock(et(*day, 15, 20))
    market = FakeMarket(clock)
    market.set_move("NVDA", et(*day, 15, 30), 4.5)
    market.set_move("NVDA", et(*day, 16, 1), 4.5 + second * 1.045)
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(*day, 15, 25))
    clock.advance(3600, sleep_gap=True)
    await clock.run_until(et(*day, 16, 33))
    assert eng.last_backfill.rows == 1 and eng.last_backfill.left_live == 1
    early, late = sorted(await eng.store.alerts(), key=lambda a: a.created_at)
    assert early.is_backfill and early.reference_type is ReferenceType.PREV_REGULAR_CLOSE
    assert early.move_pct == pytest.approx(4.5)
    assert not late.is_backfill and late.reference_type is ReferenceType.SESSION_CLOSE
    assert late.move_pct == pytest.approx(second)
    [digest] = await bus_events(eng, "digest")
    assert [i["alert_id"] for i in digest.payload["items"]] == [early.id]
    assert await bus_events(eng, "alert") == []
    await eng.stop()


async def test_three_hour_sleep_backfills_to_digest_no_live_alerts() -> None:
    # NVDA spikes +5% at 11:00 and is back to +0.5% by 11:30, all while the lid is closed
    _clock, market, eng = await _run_with_sleep(
        [(9, 0, 0.2), (11, 0, 5.0), (11, 30, 0.5)], awake_until=(9, 40), sleep_h=3
    )
    assert len(eng.heartbeat.wakes) == 1  # type: ignore[attr-defined]
    assert await bus_events(eng, "alert", "alert_deferred") == []  # nothing pushed live
    rows = [a for a in await eng.store.alerts(limit=100) if a.tickers == ["NVDA"]]  # type: ignore[attr-defined]
    assert len(rows) == 1
    row = rows[0]
    assert row.is_backfill and row.tier is Tier.DIGEST_PRIORITY and row.deferred
    assert row.kind is AlertKind.PRICE_ONLY and row.ladder_level == 4
    assert et(2026, 12, 16, 11, 0) <= row.created_at <= et(2026, 12, 16, 11, 30)
    digests = await bus_events(eng, "digest")
    assert len(digests) == 1 and digests[0].payload["reason"] == "wake"
    assert [i["alert_id"] for i in digests[0].payload["items"]] == [row.id]
    report = eng.last_backfill  # type: ignore[attr-defined]
    assert report is not None and report.bars > 0 and report.rows >= 1
    assert report.left_live == 0
    assert market.calls["data.alpaca.markets/v2/stocks/NVDA/bars"] == 1
    await eng.stop()  # type: ignore[attr-defined]


async def test_ongoing_move_at_wake_interrupts_only_if_not_alerted() -> None:
    # (a) the move first reaches 4.6% during the sleep and is still there at wake: one live
    # interrupt after the wake, nothing filed in the digest for it
    _clock, _, eng = await _run_with_sleep(
        [(9, 0, 0.2), (11, 0, 4.6)], awake_until=(9, 40), sleep_h=3
    )
    wake_at = eng.heartbeat.wakes[0].at  # type: ignore[attr-defined]
    alerts = await bus_events(eng, "alert")
    assert len(alerts) == 1
    a = alerts[0].payload
    assert a["tickers"] == ["NVDA"] and a["kind"] == "price_only" and a["tier"] == "interrupt"
    assert alerts[0].ts >= wake_at
    assert not a["is_backfill"]
    assert eng.last_backfill.left_live == 1  # type: ignore[attr-defined]
    rows = await eng.store.alerts(limit=100)  # type: ignore[attr-defined]
    assert [r.tier for r in rows if r.tickers == ["NVDA"]] == [Tier.INTERRUPT]
    await eng.stop()  # type: ignore[attr-defined]

    # (b) a move already alerted at 4% before the sleep, still on at wake: no new interrupt
    _clock, _, eng = await _run_with_sleep(
        [(9, 0, 0.2), (9, 33, 4.4), (10, 30, 4.6)], awake_until=(9, 45), sleep_h=1
    )
    alerts = await bus_events(eng, "alert")
    assert len(alerts) == 1 and alerts[0].ts < eng.heartbeat.wakes[0].at  # type: ignore[attr-defined]
    assert len([r for r in await eng.store.alerts(limit=100) if r.tickers == ["NVDA"]]) == 1  # type: ignore[attr-defined]
    await eng.stop()  # type: ignore[attr-defined]


async def test_backfill_capped_at_72h_and_uses_reserve() -> None:
    now = et(2026, 12, 16, 11, 0)
    clock = FakeClock(now)
    market = FakeMarket(clock)
    cfg = engine_settings(
        providers={"price": {"limits": {"alpaca": {"per_minute": 160, "per_day": 20}}}}
    )
    eng = make_engine(clock, market, cfg=cfg)
    await eng.start(run_children=False)
    quota = eng.quotas["alpaca"]
    assert quota.normal_limit == 18  # 10% of the day is kept for backfill and on-demand
    assert quota.try_consume(18) and not quota.has_room()

    report = await eng.backfiller.run(now - timedelta(hours=100), now)
    assert report.capped and report.since == now - timedelta(hours=72)
    starts = {
        parse_qs(r.url.query.decode())["start"][0]
        for r in market.requests
        if r.url.path.endswith("/bars")
    }
    assert starts == {"2026-12-13T16:00:00Z"}  # 72 h before 16:00 UTC, not 100 h
    bar_calls = sum(n for k, n in market.calls.items() if k.endswith("/bars"))
    assert bar_calls == 2  # the reserve allowed 2 more calls; the rest were refused
    assert quota.used == 20
    assert len([e for e in report.errors if e.startswith("bars:")]) == 3
    assert report.bars > 0
    await eng.stop()


async def test_short_gap_wakes_but_is_not_backfilled() -> None:
    _clock, market, eng = await _run_with_sleep(
        [(9, 0, 0.2)], awake_until=(9, 40), sleep_h=0.02, after_wake_min=2
    )
    assert len(eng.heartbeat.wakes) == 1  # type: ignore[attr-defined]
    assert eng.last_backfill is None  # type: ignore[attr-defined]
    assert not any(k.endswith("/bars") for k in market.calls)
    await eng.stop()  # type: ignore[attr-defined]


async def test_wake_with_network_down_keeps_catch_up_until_online() -> None:
    """3 h sleep with a +5% spike and gap news; every host still down for 3 min after the
    wake. The catch-up waits for the network, the gate goes offline then online, no
    breaker opens, and the gap reaches the wake digest as backfill, never as live news
    [D-10, O-09, O-43]."""
    clock = FakeClock(START)
    market = FakeMarket(clock)
    for hh, mm, mv in [(9, 0, 0.2), (11, 0, 5.0), (11, 30, 0.5)]:
        market.set_move("NVDA", et(2026, 12, 16, hh, mm), mv)
    for i, (src, title) in enumerate(
        [
            ("Reuters", "Nvidia preliminary quarterly revenue beats estimates"),
            ("Bloomberg", "Nvidia says quarterly revenue came in above estimates"),
            ("CNBC", "Nvidia preliminary earnings beat analyst estimates"),
        ]
    ):
        market.add_news(
            FakeNews("NVDA", et(2026, 12, 16, 11, 0), title, f"https://{src.lower()}.com/n{i}", src)
        )
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(2026, 12, 16, 9, 40))
    wake = clock.now() + timedelta(hours=3)
    market.down_windows.append((wake - timedelta(hours=4), wake + timedelta(minutes=3)))
    clock.advance(3 * 3600, sleep_gap=True)
    await clock.run_until(wake + timedelta(seconds=150))
    assert eng.netgate.offline and eng._catchup is not None  # still pending
    assert await bus_events(eng, "digest") == []
    await clock.run_until(wake + timedelta(minutes=15))

    for st in [*eng.price_chain.status(), *eng.news_chain.status()]:
        assert st.breaker is BreakerState.CLOSED, st
    kinds = [e.payload["kind"] for e in await bus_events(eng, "status")]
    assert kinds.count("offline") == 1 and kinds.count("online") == 1
    assert kinds.index("offline") < kinds.index("online")
    assert eng._catchup is None
    rep = eng.last_backfill
    assert rep is not None and rep.bars > 0 and rep.articles == 3 and rep.rows >= 1
    digests = await bus_events(eng, "digest")
    assert len(digests) == 1 and digests[0].payload["reason"] == "wake"
    assert digests[0].payload["items"]
    assert await bus_events(eng, "alert", "alert_deferred") == []  # nothing pushed live
    rows = await eng.store.alerts(limit=100)
    assert rows and all(r.is_backfill for r in rows)
    await eng.stop()


async def test_backfill_error_keeps_catch_up_and_retries() -> None:
    clock = FakeClock(START)
    market = FakeMarket(clock)
    market.set_move("NVDA", et(2026, 12, 16, 9, 0), 0.2)
    market.set_move("NVDA", et(2026, 12, 16, 11, 0), 5.0)
    market.set_move("NVDA", et(2026, 12, 16, 11, 30), 0.5)
    eng = make_engine(clock, market)
    real = eng.backfiller.run
    calls: list[object] = []

    async def flaky(since: object, until: object) -> object:
        calls.append(until)
        if len(calls) == 1:
            raise RuntimeError("clusterer blew up")
        return await real(since, until)  # type: ignore[arg-type]

    eng.backfiller.run = flaky  # type: ignore[method-assign]
    await eng.start()
    await clock.run_until(et(2026, 12, 16, 9, 40))
    clock.advance(3 * 3600, sleep_gap=True)
    await clock.run_until(clock.now() + timedelta(minutes=5))
    assert len(calls) == 2  # failed once, retried after the backoff
    assert eng._catchup is None and eng.last_backfill is not None
    digests = await bus_events(eng, "digest")
    assert len(digests) == 1 and digests[0].payload["reason"] == "wake"
    assert await bus_events(eng, "alert") == []
    await eng.stop()


async def test_long_outage_is_backfilled_on_reconnect() -> None:
    """Not a sleep: the Wi-Fi drops for 20 min while a +5% spike comes and goes. On
    reconnect the gap is backfilled into a digest, never pushed live."""
    clock = FakeClock(START)
    market = FakeMarket(clock)
    market.set_move("NVDA", et(2026, 12, 16, 9, 0), 0.2)
    market.set_move("NVDA", et(2026, 12, 16, 9, 50), 5.0)
    market.set_move("NVDA", et(2026, 12, 16, 10, 0), 0.4)
    market.down_windows.append((et(2026, 12, 16, 9, 45), et(2026, 12, 16, 10, 5)))
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(2026, 12, 16, 10, 20))
    assert eng.heartbeat.wakes == []
    rep = eng.last_backfill
    assert rep is not None and rep.rows >= 1
    digests = await bus_events(eng, "digest")
    assert len(digests) == 1 and digests[0].payload["reason"] == "reconnect"
    assert await bus_events(eng, "alert", "alert_deferred") == []
    await eng.stop()


async def test_catch_up_that_never_succeeds_stops_blocking_live_polling() -> None:
    """A backfill bug must not freeze live prices: after the bounded wait live polling
    resumes (a ``catchup_failed`` status names the gap) and a +5% move alerts; the gap is
    retried in the background and digested once it works, never pushed live [D-02, O-07]."""
    clock = FakeClock(START)
    market = FakeMarket(clock)
    market.set_move("NVDA", et(2026, 12, 16, 9, 0), 0.2)
    market.set_move("NVDA", et(2026, 12, 16, 11, 0), 5.0)  # in the gap
    market.set_move("NVDA", et(2026, 12, 16, 11, 30), 0.5)
    market.set_move("AMZN", et(2026, 12, 16, 12, 44), -5.0)  # live, right after the wake
    eng = make_engine(clock, market)
    real = eng.backfiller.run
    broken = [True]

    async def run(since: object, until: object, **kw: object) -> object:
        if broken[0]:
            raise RuntimeError("deterministic replay bug")
        return await real(since, until, **kw)  # type: ignore[arg-type]

    eng.backfiller.run = run  # type: ignore[method-assign]
    await eng.start()
    await clock.run_until(et(2026, 12, 16, 9, 40))
    clock.advance(3 * 3600, sleep_gap=True)
    wake = clock.now()
    await clock.run_until(wake + timedelta(minutes=2, seconds=30))
    failed = [e for e in await bus_events(eng, "status") if e.payload["kind"] == "catchup_failed"]
    assert len(failed) == 1 and failed[0].ts <= wake + timedelta(minutes=2, seconds=5)
    assert failed[0].payload["gap_from"] < failed[0].payload["gap_to"]
    await clock.run_until(wake + timedelta(minutes=8))
    amzn = eng.book.state("AMZN")
    assert amzn.observed_at is not None and amzn.observed_at > wake  # live prices flow
    alerts = await bus_events(eng, "alert")
    assert [(a.payload["tickers"], a.payload["kind"]) for a in alerts] == [(["AMZN"], "price_only")]
    assert eng._catchup is not None  # the gap is still owed
    broken[0] = False  # the bug is fixed (or the transient cause passed)
    await clock.run_until(clock.now() + timedelta(minutes=10))
    assert eng._catchup is None
    rows = [a for a in await eng.store.alerts(limit=100) if a.tickers == ["NVDA"]]
    assert rows and all(r.is_backfill and r.tier is not Tier.INTERRUPT for r in rows)
    digests = await bus_events(eng, "digest")
    assert digests and any(i["ticker"] == "NVDA" for i in digests[-1].payload["items"])
    assert len(await bus_events(eng, "alert")) == 1  # nothing from the gap went live
    await eng.stop()


async def test_frozen_gap_retry_fetches_its_own_window_for_news() -> None:
    """3 gap articles, the catch-up fails 4 times (live polling resumes after 3 and moves the
    watermarks on), then works: all 3 articles reach the digest exactly once, none live."""
    clock = FakeClock(START)
    market = FakeMarket(clock)
    market.set_move("NVDA", et(2026, 12, 16, 9, 0), 0.2)
    titles = [
        ("Reuters", "Nvidia preliminary quarterly revenue beats estimates"),
        ("Bloomberg", "Nvidia says quarterly revenue came in above estimates"),
        ("CNBC", "Nvidia preliminary earnings beat analyst estimates"),
    ]
    for i, (src, title) in enumerate(titles):
        url = f"https://{src.lower()}.com/gap-{i}"
        market.add_news(FakeNews("NVDA", et(2026, 12, 16, 10, 30), title, url, src))
    eng = make_engine(clock, market)
    real = eng.backfiller.run
    calls: list[bool] = []

    async def run(since: object, until: object, **kw: object) -> object:
        calls.append(bool(kw.get("detached")))
        if len(calls) <= 4:
            raise RuntimeError("replay bug")
        return await real(since, until, **kw)  # type: ignore[arg-type]

    eng.backfiller.run = run  # type: ignore[method-assign]
    await eng.start()
    await clock.run_until(et(2026, 12, 16, 9, 40))
    clock.advance(3 * 3600, sleep_gap=True)
    wake = clock.now()
    await clock.run_until(wake + timedelta(minutes=15))
    assert calls[:3] == [False, False, False] and calls[3:] == [True, True]  # 4 fail, 1 ok
    assert eng._catchup is None
    assert eng.book.state("NVDA").observed_at > wake  # live polling ran meanwhile
    gap_ids = {a.id for a in await eng.store.recent_articles("NVDA", et(2026, 12, 16, 10, 0))}
    assert len(gap_ids) == 3
    stories = [s for s in eng.clusterer.stories("NVDA") if set(s.article_ids) & gap_ids]
    assert len(stories) == 1 and set(stories[0].article_ids) == gap_ids  # ingested once
    digests = await bus_events(eng, "digest")
    items = [i for d in digests for i in d.payload["items"] if i["story_id"] == stories[0].id]
    assert len(items) == 1
    assert await bus_events(eng, "alert", "alert_deferred") == []
    rows = [a for a in await eng.store.alerts(limit=100) if a.story_id == stories[0].id]
    assert rows and all(r.is_backfill for r in rows)
    await eng.stop()
