"""Wi-Fi loss: offline, stale but served, back within a minute, breakers untouched (P8a)
[O-43, D-02]."""

from __future__ import annotations

from datetime import timedelta

import httpx

from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.models import BreakerState, Freshness
from tests.fakes.market import FakeMarket, bus_events, engine_settings, make_engine, uk

DAY = (2026, 12, 16)


async def test_wifi_loss_30_min_recovers_fast() -> None:
    clock = FakeClock(uk(*DAY, 14, 40))
    market = FakeMarket(clock)
    down_from, down_to = uk(*DAY, 15, 0), uk(*DAY, 15, 30)
    market.down_windows.append((down_from, down_to))  # every transport: ConnectError
    eng = make_engine(clock, market)
    await eng.start()
    app = create_app(engine_settings(), engine=eng)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
    await clock.run_until(down_from)
    assert all(eng.book.state(s).freshness is Freshness.FRESH for s in eng.symbols)

    t = down_from
    while t < down_to:  # /state answers throughout the outage, from memory
        t += timedelta(minutes=5)
        await clock.run_until(min(t, down_to - timedelta(seconds=1)))
        r = await client.get("/state")
        assert r.status_code == 200
        rows = r.json()
        assert len(rows) == 5 and all(row["price"] and row["as_of"] for row in rows)
        if t >= down_from + timedelta(minutes=3):
            assert all(row["stale"] for row in rows)
            health = (await client.get("/health")).json()
            assert health["network"]["offline"] is True and health["degraded"] is True

    await clock.run_until(down_to + timedelta(seconds=60))
    for s in eng.symbols:  # first fresh quote within 60 s of the Wi-Fi coming back
        st = eng.book.state(s)
        assert st.observed_at is not None and down_to <= st.observed_at <= down_to + timedelta(
            seconds=60
        )
        assert st.freshness is Freshness.FRESH
    status = [e.payload for e in await bus_events(eng, "status")]
    offline = [p for p in status if p["kind"] == "offline"]
    online = [p for p in status if p["kind"] == "online"]
    assert len(offline) == 1 and len(online) == 1
    assert down_from <= _ts(offline[0]["since"]) <= down_from + timedelta(minutes=2)
    assert down_to <= _ts(online[0]["at"]) <= down_to + timedelta(seconds=15)
    # every breaker still CLOSED: the outage was the network, not the providers [O-43]
    for st in [*eng.price_chain.status(), *eng.news_chain.status()]:
        assert st.breaker is BreakerState.CLOSED, st
    assert await bus_events(eng, "alert", "alert_deferred") == []
    r = await client.get("/state")
    assert not any(row["stale"] for row in r.json())
    await client.aclose()
    await eng.stop()


def _ts(v: str):  # type: ignore[no-untyped-def]
    from datetime import datetime

    return datetime.fromisoformat(v)
