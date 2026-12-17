"""PricePoller: session cadence and store writes (ARCH 3.1) [O-07, O-20, D-02]."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import respx

from newsengine.clock import FakeClock
from newsengine.models import Freshness
from newsengine.prices.poller import PricePoller
from newsengine.scheduling import Cadence
from newsengine.store.memory import InMemoryStore
from tests.fakes.prices import CAL, FINNHUB_QUOTE, build_service, et, finnhub_body

NO_JITTER = replace(Cadence.price(60, 60), jitter=0.0)


def make_poller(clock: FakeClock, store: InMemoryStore | None = None) -> PricePoller:
    service, _, _ = build_service(clock)
    return PricePoller(service, store or InMemoryStore(), CAL, NO_JITTER, tickers=["nvda"])


def live_finnhub(clock: FakeClock) -> respx.Route:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=finnhub_body(101.0, 100.0, clock.now()))

    return respx.get(FINNHUB_QUOTE).mock(side_effect=answer)


async def drive(poller: PricePoller, clock: FakeClock, until: datetime) -> None:
    """Discrete-event loop: poll when due, jump to the next due time."""
    while clock.now() < until:
        now = clock.now()
        await poller.tick(now)
        nxt = min(poller.next_due(now), until)
        clock.advance((nxt - now).total_seconds())


@respx.mock
async def test_polls_only_between_0400_and_2000_et() -> None:
    clock = FakeClock(et(2026, 12, 17, 0, 0))
    route = live_finnhub(clock)
    poller = make_poller(clock)
    await drive(poller, clock, et(2026, 12, 18, 0, 0))
    assert route.call_count == 960  # 04:00 to 19:59 ET every 60 s
    first, last = route.calls[0].request, route.calls[-1].request
    assert first.url.params["symbol"] == "NVDA" and last is not first

    clock2 = FakeClock(et(2026, 12, 25, 0, 0))  # Christmas Day: closed
    route2 = live_finnhub(clock2)
    before = route2.call_count
    await drive(make_poller(clock2), clock2, et(2026, 12, 26, 0, 0))
    assert route2.call_count == before


@respx.mock
async def test_ticks_and_latest_written_to_store() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0))
    store = InMemoryStore()
    poller = make_poller(clock, store)
    frozen = clock.now()
    respx.get(FINNHUB_QUOTE).respond(json=finnhub_body(101.0, 100.0, frozen))
    await poller.tick(clock.now())
    clock.advance(60)
    await poller.tick(clock.now())  # same provider timestamp: no second tick row
    respx.get(FINNHUB_QUOTE).respond(json=finnhub_body(102.0, 100.0, clock.now()))
    clock.advance(1)
    await poller.tick(clock.now())
    ticks = await store.ticks("NVDA", frozen - timedelta(hours=1), clock.now())
    assert [t.price for t in ticks] == [101.0, 102.0]
    assert all(t.source == "finnhub" for t in ticks)
    latest = await store.latest("NVDA")
    assert latest is not None and latest.price == 102.0 and latest.prev_close == 100.0
    assert latest.ref_provisional and latest.freshness is Freshness.FRESH
    assert poller.polls == 3


async def test_closed_market_tick_is_a_no_op() -> None:
    clock = FakeClock(et(2026, 12, 19, 12, 0))  # Saturday
    poller = make_poller(clock)
    assert await poller.tick(clock.now()) == []
    assert poller.next_due(clock.now()) == et(2026, 12, 21, 4, 0)  # Monday 04:00 ET


@respx.mock
async def test_run_loop_on_fake_clock() -> None:
    clock = FakeClock(et(2026, 12, 17, 3, 58))
    route = live_finnhub(clock)
    poller = make_poller(clock)
    task = asyncio.create_task(poller.run(clock, max_runs=3))
    await clock.run_until(et(2026, 12, 17, 4, 5))
    assert await task == 3
    assert route.call_count == 3


class _BrokenStore(InMemoryStore):
    async def set_latest(self, p: object) -> None:  # type: ignore[override]
        raise RuntimeError("mongo down")


@respx.mock
async def test_store_failure_does_not_stop_polling() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0))
    live_finnhub(clock)
    poller = make_poller(clock, _BrokenStore())
    assert len(await poller.tick(clock.now())) == 1
