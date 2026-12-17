"""Alpaca IEX snapshots and bars against synthetic recorded fixtures (ARCH 7.2) [O-20, O-39]."""

from __future__ import annotations

from datetime import UTC, date, datetime

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.models import BarRes, Session
from newsengine.providers.http import make_client
from newsengine.providers.price.alpaca import AlpacaPrice, parse_ts
from newsengine.reliability.errors import AuthError, BadData, StaleData
from tests.fakes.prices import (
    ALPACA_SNAPSHOTS,
    CAL,
    FAKE_ALPACA_ID,
    FAKE_ALPACA_SEC,
    TICKERS,
    load,
)

T = datetime(2026, 12, 17, 15, 0, 5, tzinfo=UTC)  # 10:00:05 ET


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T)


def adapter(client: httpx.AsyncClient, clock: FakeClock) -> AlpacaPrice:
    return AlpacaPrice(client, FAKE_ALPACA_ID, FAKE_ALPACA_SEC, clock=clock, calendar=CAL)


async def test_one_call_for_five_symbols(clock: FakeClock) -> None:
    body = load("alpaca", "snapshots_5.json")
    with respx.mock() as mock:
        route = mock.get(ALPACA_SNAPSHOTS).respond(json=body)
        async with make_client("alpaca") as client:
            quotes = await adapter(client, clock).get_quotes(TICKERS)
    assert route.call_count == 1
    request = route.calls.last.request
    assert request.url.params["symbols"] == "NVDA,AAPL,MSFT,GOOGL,AMZN"
    assert request.url.params["feed"] == "iex"
    assert request.headers["APCA-API-KEY-ID"] == FAKE_ALPACA_ID
    assert [q.ticker for q in quotes] == TICKERS
    for q in quotes:
        assert q.prev_close == body[q.ticker]["prevDailyBar"]["c"]
        assert q.prev_close_date == date(2026, 12, 16)  # dated close [O-39]
        assert q.price == body[q.ticker]["latestTrade"]["p"]
        assert q.observed_at == datetime(2026, 12, 17, 14, 59, 58, 123456, tzinfo=UTC)
        assert q.source == "alpaca"


async def test_empty_outside_iex_hours_is_stale(clock: FakeClock) -> None:
    with respx.mock() as mock:
        mock.get(ALPACA_SNAPSHOTS).respond(json=load("alpaca", "snapshots_stale.json"))
        async with make_client("alpaca") as client:
            with pytest.raises(StaleData) as info:
                await adapter(client, clock).get_quotes(TICKERS)
    assert len(info.value.data) == 5  # the stale answer is kept for the caller [O-26]


async def test_yesterdays_trade_is_fine_when_market_closed() -> None:
    clock = FakeClock(datetime(2026, 12, 19, 15, 0, tzinfo=UTC))  # Saturday
    with respx.mock() as mock:
        mock.get(ALPACA_SNAPSHOTS).respond(json=load("alpaca", "snapshots_stale.json"))
        async with make_client("alpaca") as client:
            quotes = await adapter(client, clock).get_quotes(["NVDA"])
    assert len(quotes) == 1


async def test_missing_symbols_and_empty_answer(clock: FakeClock) -> None:
    body = load("alpaca", "snapshots_5.json")
    with respx.mock() as mock:
        mock.get(ALPACA_SNAPSHOTS).respond(json={"NVDA": body["NVDA"]})
        async with make_client("alpaca") as client:
            quotes = await adapter(client, clock).get_quotes(["NVDA", "ZZZZ"])
            assert [q.ticker for q in quotes] == ["NVDA"]
        mock.get(ALPACA_SNAPSHOTS).respond(json={})
        async with make_client("alpaca") as client:
            with pytest.raises(BadData):
                await adapter(client, clock).get_quotes(["ZZZZ"])


async def test_auth_error(clock: FakeClock) -> None:
    with respx.mock() as mock:
        mock.get(ALPACA_SNAPSHOTS).respond(403, json={"message": "forbidden"})
        async with make_client("alpaca") as client:
            with pytest.raises(AuthError):
                await adapter(client, clock).get_quotes(TICKERS)


async def test_bars_parsed_and_paged(clock: FakeClock) -> None:
    page = load("alpaca", "bars_NVDA_5m.json")
    first = {**page, "bars": page["bars"][:2], "next_page_token": "abc"}
    second = {**page, "bars": page["bars"][2:], "next_page_token": None}
    with respx.mock() as mock:
        route = mock.get("https://data.alpaca.markets/v2/stocks/NVDA/bars")
        route.side_effect = [httpx.Response(200, json=first), httpx.Response(200, json=second)]
        async with make_client("alpaca") as client:
            bars = await adapter(client, clock).get_bars(
                "NVDA", datetime(2026, 12, 17, 14, 30, tzinfo=UTC), T, "5m"
            )
    assert route.call_count == 2
    assert route.calls[0].request.url.params["timeframe"] == "5Min"
    assert route.calls[1].request.url.params["page_token"] == "abc"
    assert [b.c for b in bars] == [181.4, 181.9, 182.41]
    assert all(b.res is BarRes.M5 and b.symbol == "NVDA" for b in bars)
    assert bars[0].n == 610


def test_parse_ts_rejects_garbage() -> None:
    with pytest.raises(BadData):
        parse_ts("yesterday")
    with pytest.raises(BadData):
        parse_ts(None)


async def test_symbol_without_trade_is_skipped_not_fatal(clock: FakeClock) -> None:
    """Review #16 item 6: one bad symbol keeps the rest of the batch."""
    body = load("alpaca", "snapshots_5.json")
    body["AAPL"] = {k: v for k, v in body["AAPL"].items() if k != "latestTrade"}
    body["MSFT"]["latestTrade"]["t"] = "garbage"
    with respx.mock() as mock:
        mock.get(ALPACA_SNAPSHOTS).respond(json=body)
        async with make_client("alpaca") as client:
            quotes = await adapter(client, clock).get_quotes(TICKERS)
    assert [q.ticker for q in quotes] == ["NVDA", "GOOGL", "AMZN"]


async def test_daily_bars_are_regular_session(clock: FakeClock) -> None:
    page = load("alpaca", "bars_NVDA_5m.json")
    with respx.mock() as mock:
        mock.get("https://data.alpaca.markets/v2/stocks/NVDA/bars").respond(json=page)
        async with make_client("alpaca") as client:
            bars = await adapter(client, clock).get_bars("NVDA", T, T, "1d")
    assert all(b.session is Session.REGULAR for b in bars)
