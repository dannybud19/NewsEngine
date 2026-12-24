"""The fixture day end to end, determinism, outages and the summary sweeper (P8a)
[D-02, D-07, D-08, D-14, O-15, O-35, O-40, O-41]."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest

from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.models import AlertKind, ReasonStatus, Tier
from newsengine.summarise import FakeSummariser
from tests.fakes import fixture_day
from tests.fakes.market import (
    FakeMarket,
    FakeNews,
    bus_events,
    engine_settings,
    et,
    make_engine,
    uk,
)

D1, D2 = (2026, 12, 16), (2026, 12, 17)


def _pushes(run: fixture_day.DayRun) -> list[tuple[str, str, tuple[str, ...]]]:
    return [
        (e.type, e.payload["kind"], tuple(e.payload["tickers"]))
        for e in run.events
        if e.type in ("alert", "alert_deferred", "alert_updated")
    ]


@pytest.mark.slow
async def test_fixture_day_end_to_end() -> None:
    run = await fixture_day.cached_day()
    assert run.misses == 0  # every request the engine made was in the recordings
    assert _pushes(run) == [
        ("alert", "early_move", ("NVDA",)),
        ("alert", "price_only", ("AMZN",)),
        ("alert_updated", "price_only", ("AMZN",)),
        ("alert", "market_wide", ("AAPL", "GOOGL", "MSFT")),
        ("alert_deferred", "news_and_move", ("MSFT",)),
    ]
    ev = {(e.type, e.payload["tickers"][0]): e for e in run.events if e.type.startswith("alert")}

    # NVDA: heavy story, then a 2.5% fall after it, measured from the price when the story
    # was first seen (move_day stays under 4%) [D-07, D-08, O-35]
    nvda = ev[("alert", "NVDA")].payload
    assert nvda["tier"] == Tier.INTERRUPT.value
    assert abs(nvda["move_pct"]) < 4 and nvda["move_since_news_pct"] == pytest.approx(
        -2.49, abs=0.02
    )
    assert nvda["news_ref_price"] == pytest.approx(180 * 1.003)
    assert nvda["corroboration"] == "confirmed" and nvda["reason_status"] == "summarised"
    assert uk(*D1, 14, 50) <= ev[("alert", "NVDA")].ts <= uk(*D1, 14, 53)

    # AMZN: price-only, pushed one held poll after the move confirmed; the cause attaches to
    # the same alert later (alert_updated, not a second alert) [O-15, O-40]
    amzn = ev[("alert", "AMZN")]
    assert amzn.payload["reason"] == "No clear news yet." and amzn.payload["story_id"] is None
    assert uk(*D1, 16, 2) <= amzn.ts <= uk(*D1, 16, 4)  # 11:00 move, 2 confirm polls + hold
    upd = ev[("alert_updated", "AMZN")].payload
    assert upd["id"] == amzn.payload["id"] and upd["story_id"] is not None
    assert "Amazon Web Services outage" in upd["reason"]

    # the 3-ticker dip is one market_wide alert, counted once [O-24, O-40]
    mw = ev[("alert", "AAPL")].payload
    assert mw["members"] == ["AAPL", "GOOGL", "MSFT"] and mw["direction"] == "down"

    # MSFT earnings after hours: deferred (quiet hours) then on top of the 09:00 UK digest
    msft = ev[("alert_deferred", "MSFT")].payload
    assert msft["tier"] == Tier.DIGEST_PRIORITY.value and msft["extended"] is True
    assert [d.created_at for d in run.digests] == [uk(*D2, 9, 0)]
    top = run.digests[0].items[0]
    assert top.ticker == "MSFT" and top.story_id == msft["story_id"]
    assert top.event_type is not None and top.event_type.value == "earnings"

    # stored rows: the pushed ones, plus digest-tier rows that never pushed
    pushed = [a for a in run.alerts if a.tier is Tier.INTERRUPT]
    assert sorted(a.kind for a in pushed) == sorted(
        [AlertKind.EARLY_MOVE, AlertKind.PRICE_ONLY, AlertKind.MARKET_WIDE]
    )
    assert all(a.seq is not None for a in pushed)
    # noise (AAPL explainer, GOOGL product news) never makes an Alert row
    stories = await run.engine.store.stories(fixture_day.START - timedelta(days=1), limit=100)
    noisy = {s.ticker for s in stories if s.event_type.value in ("price_explainer", "product")}
    assert noisy == {"AAPL", "GOOGL"}
    assert not [a for a in run.alerts if a.story_id in {s.id for s in stories if s.ticker in noisy}]


def _canon(run: fixture_day.DayRun) -> list[Any]:
    events = [(e.seq, e.type, str(e.ts), e.payload) for e in run.events]
    rows = [a.model_dump(mode="json") for a in run.alerts]
    return [events, rows]


@pytest.mark.slow
async def test_fixture_day_deterministic() -> None:
    a = await fixture_day.replay_day(until=et(*D1, 17, 0))
    b = await fixture_day.replay_day(until=et(*D1, 17, 0))
    assert _canon(a) == _canon(b)
    assert len([e for e in a.events if e.type == "alert"]) == 3


async def test_all_providers_down_state_still_served() -> None:
    clock = FakeClock(et(*D1, 9, 40))
    market = FakeMarket(clock)
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(*D1, 9, 50))
    market.down = True  # every provider, every host
    await clock.run_until(et(*D1, 11, 0))
    app = create_app(engine_settings(), engine=eng)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as c:
        rows = (await c.get("/state")).json()
        detail = await c.get("/tickers/NVDA")
        health = (await c.get("/health")).json()
        healthz = await c.get("/healthz")
    assert [r["symbol"] for r in rows] == eng.symbols
    assert all(r["price"] is not None and r["stale"] and r["as_of"] for r in rows)
    assert detail.status_code == 200 and detail.json()["stale"] is True
    assert health["network"]["offline"] is True
    assert healthz.status_code == 200  # provider trouble is not a liveness failure
    await eng.stop()


async def test_summary_sweeper_patches_unsummarised() -> None:
    clock = FakeClock(et(*D1, 9, 40))
    market = FakeMarket(clock)
    market.set_move("NVDA", et(*D1, 9, 0), 0.2)
    market.set_move("NVDA", et(*D1, 9, 48), -2.4)
    titles = (
        ("Reuters", "reuters.com", "Nvidia preliminary quarterly revenue misses estimates"),
        ("Bloomberg", "bloomberg.com", "Nvidia says quarterly revenue came in below estimates"),
        ("CNBC", "cnbc.com", "Nvidia preliminary earnings miss analyst estimates"),
    )
    for src, host, title in titles:
        market.add_news(
            FakeNews("NVDA", et(*D1, 9, 45), title, f"https://www.{host}/nv/", src, "Miss.")
        )
    summariser = FakeSummariser("overloaded", clock=clock)
    eng = make_engine(clock, market, summariser=summariser)
    await eng.start()
    await clock.run_until(et(*D1, 9, 55))
    alerts = await bus_events(eng, "alert")
    assert len(alerts) == 1
    first = alerts[0].payload
    assert first["seq"] == alerts[0].seq
    assert first["reason_status"] == ReasonStatus.UNSUMMARISED.value  # headline fallback
    summariser.mode = "ok"  # the API is back
    await clock.run_until(et(*D1, 10, 10))  # breaker cooldown (5 min) + sweeper period
    updated = await bus_events(eng, "alert_updated")
    assert len(updated) == 1
    u = updated[0].payload
    assert u["seq"] == first["seq"]  # the alert cursor survives reason updates
    assert u["id"] == first["id"] and u["reason_status"] == ReasonStatus.SUMMARISED.value
    stored = next(a for a in await eng.store.alerts(limit=10) if a.id == first["id"])
    assert stored.reason_status is ReasonStatus.SUMMARISED and stored.seq == alerts[0].seq
    await eng.stop()


async def test_start_warns_about_hashing_even_when_explicitly_selected() -> None:
    from structlog.testing import capture_logs

    clock = FakeClock(et(*D1, 9, 40))
    eng = make_engine(clock, FakeMarket(clock))
    with capture_logs() as logs:
        await eng.start()
    assert any(
        row["log_level"] == "warning"
        and row.get("embedder") == "hashing"
        and "ML=1" in row.get("action", "")
        for row in logs
    )
    await eng.stop()
