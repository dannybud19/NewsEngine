"""Wake backfill: the gap goes to the digest, never to a live push (P8a) [D-10, O-09, O-41]."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import parse_qs

from newsengine.clock import FakeClock
from newsengine.models import AlertKind, Tier
from tests.fakes.market import FakeMarket, bus_events, engine_settings, et, make_engine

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
