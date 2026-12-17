"""PriceService over a real FailoverChain with respx-mocked adapters (ARCH 6, 8) [D-05, O-26,
O-39]."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx
import respx

from newsengine.clock import FakeClock
from newsengine.models import Confidence
from newsengine.reliability.errors import StaleData
from tests.fakes.prices import (
    ALPACA_SNAPSHOTS,
    FINNHUB_QUOTE,
    TICKERS,
    alpaca_snap,
    build_service,
    et,
    finnhub_body,
    load,
)

D16 = date(2026, 12, 16)


async def test_finnhub_down_alpaca_used() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0, 5))
    service, chain, _ = build_service(clock)
    with respx.mock() as mock:
        fh = mock.get(FINNHUB_QUOTE).respond(500)
        mock.get(ALPACA_SNAPSHOTS).respond(json=load("alpaca", "snapshots_5.json"))
        quotes = await service.poll(TICKERS)
    assert fh.call_count == 3  # retried 3 times on the first symbol, then failed over
    assert {q.source for q in quotes} == {"alpaca"} and len(quotes) == 5
    assert service.last_provider == "alpaca"
    assert chain.breakers["finnhub"].failures == 1


async def test_disagreement_marks_low_confidence() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0, 5))
    events: list[tuple[str, dict[str, Any]]] = []
    service, _, book = build_service(
        clock, cross_check_every=1, on_event=lambda k, p: events.append((k, p))
    )
    t = clock.now() - timedelta(seconds=2)
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(json=finnhub_body(104.2, 100.0, t))
        alpaca = mock.get(ALPACA_SNAPSHOTS)
        alpaca.respond(json={"NVDA": alpaca_snap(103.6, t, 100.0, D16)})
        await service.poll(["NVDA"])
        s = book.state("NVDA", clock.now())
        assert s.ref_price == 100.0 and s.ref_source == "alpaca"  # dated close pinned [O-39]
        assert s.move_day is not None and abs(s.move_day - 4.2) < 1e-9
        assert s.disagreement and s.confidence is Confidence.LOW
        assert events[-1][0] == "price_disagreement"
        # agreement on the next cross-check clears the flag
        alpaca.respond(json={"NVDA": alpaca_snap(104.1, t, 100.0, D16)})
        await service.poll(["NVDA"])
    s = book.state("NVDA", clock.now())
    assert not s.disagreement and s.confidence is Confidence.HIGH


async def test_frozen_primary_fails_over() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0, 5))
    service, chain, _ = build_service(clock, cross_check_every=1, frozen_polls=5)
    frozen_t = clock.now() - timedelta(seconds=1)
    step = [0]

    def moving(request: httpx.Request) -> httpx.Response:
        step[0] += 1
        t = clock.now() - timedelta(seconds=1)
        return httpx.Response(200, json={"NVDA": alpaca_snap(100.0 + step[0] * 0.1, t, 99.0, D16)})

    sources = []
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(json=finnhub_body(100.5, 99.0, frozen_t))
        mock.get(ALPACA_SNAPSHOTS).mock(side_effect=moving)
        for _ in range(6):
            quotes = await service.poll(["NVDA"])
            sources.append(quotes[0].source)
            if quotes[0].source == "alpaca":
                assert isinstance(dict(chain.last_results).get("finnhub"), StaleData)
            clock.advance(30)  # Finnhub's t stays well inside the 180 s age limit
    assert sources == ["finnhub"] * 4 + ["alpaca"] * 2


async def test_prev_close_mismatch_logged() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0, 5))
    events: list[tuple[str, dict[str, Any]]] = []
    service, _, book = build_service(clock, on_event=lambda k, p: events.append((k, p)))
    t = clock.now() - timedelta(seconds=2)
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(json=finnhub_body(101.0, 100.0, t))
        mock.get(ALPACA_SNAPSHOTS).respond(json={"NVDA": alpaca_snap(101.0, t, 100.7, D16)})
        [check] = await service.reconcile_prev_close(["NVDA"])
    assert check.mismatch and abs(check.gap_pct - 0.7) < 1e-9
    assert check.values == {"finnhub": 100.0, "alpaca": 100.7}
    kind, payload = events[-1]
    assert kind == "prev_close_mismatch" and payload["ticker"] == "NVDA"
    s = book.state("NVDA", clock.now())
    assert s.ref_mismatch and s.confidence is Confidence.LOW


async def test_reconcile_agreeing_sources_no_flag() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0, 5))
    service, _, book = build_service(clock)
    t = clock.now() - timedelta(seconds=2)
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(json=finnhub_body(101.0, 100.0, t))
        mock.get(ALPACA_SNAPSHOTS).respond(json={"NVDA": alpaca_snap(101.0, t, 100.2, D16)})
        await service.poll(["NVDA"])
        [check] = await service.reconcile_prev_close(["NVDA"])
        assert not check.mismatch and "pinned:finnhub" in check.values
        mock.get(FINNHUB_QUOTE).respond(500)
        mock.get(ALPACA_SNAPSHOTS).respond(500)
        assert await service.reconcile_prev_close(["NVDA"]) == []
    assert not book.state("NVDA", clock.now()).ref_mismatch


async def test_provider_change_event_and_cross_check_skipped_when_alone() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0, 5))
    events: list[str] = []
    service, _, _ = build_service(
        clock, cross_check_every=1, on_event=lambda k, p: events.append(k)
    )
    t = clock.now() - timedelta(seconds=2)
    with respx.mock() as mock:
        fh = mock.get(FINNHUB_QUOTE).respond(json=finnhub_body(101.0, 100.0, t))
        mock.get(ALPACA_SNAPSHOTS).respond(500)  # cross-check source down: poll still works
        assert (await service.poll(["NVDA"]))[0].source == "finnhub"
        fh.respond(429, headers={"Retry-After": "120"})
        mock.get(ALPACA_SNAPSHOTS).respond(json={"NVDA": alpaca_snap(101.0, t, 100.0, D16)})
        assert (await service.poll(["NVDA"]))[0].source == "alpaca"
    assert "price_provider_changed" in events
