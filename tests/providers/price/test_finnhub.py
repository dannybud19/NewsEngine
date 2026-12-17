"""Finnhub /quote adapter against synthetic recorded fixtures (ARCH 7.2) [O-20, O-32, O-45]."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.models import Session
from newsengine.providers.base import Capability
from newsengine.providers.http import make_client
from newsengine.providers.price.finnhub import FinnhubPrice
from newsengine.recording.recorder import Recorder
from newsengine.reliability.errors import (
    BadData,
    ProviderError,
    RateLimited,
    StaleData,
    TransientError,
)
from tests.fakes.prices import CAL, FAKE_FINNHUB, FINNHUB_QUOTE, finnhub_body, load, settings

T = datetime(2026, 12, 17, 15, 0, 5, tzinfo=UTC)  # 10:00:05 ET, regular session


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T)


def adapter(client: httpx.AsyncClient, clock: FakeClock) -> FinnhubPrice:
    return FinnhubPrice(client, FAKE_FINNHUB, clock=clock, calendar=CAL)


async def test_parses_quote(clock: FakeClock) -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(FINNHUB_QUOTE, params={"symbol": "NVDA"}).respond(
            json=load("finnhub", "quote_NVDA.json")
        )
        async with make_client("finnhub") as client:
            [q] = await adapter(client, clock).get_quotes(["NVDA"])
    assert q.ticker == "NVDA"
    assert q.price == 182.5  # c
    assert q.prev_close == 180.4  # pc
    assert q.prev_close_date is None  # undated: cross-check only [O-39]
    assert q.observed_at == datetime(2026, 12, 17, 14, 59, 55, tzinfo=UTC)  # t, as UTC
    assert q.fetched_at == T
    assert q.source == "finnhub"
    assert q.session is Session.REGULAR and not q.is_extended


async def test_429_maps_to_rate_limited_with_retry_after(clock: FakeClock) -> None:
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(
            429, headers={"Retry-After": "30"}, json=load("finnhub", "error_429.json")
        )
        async with make_client("finnhub") as client:
            with pytest.raises(RateLimited) as info:
                await adapter(client, clock).get_quotes(["NVDA"])
    assert info.value.retry_after == 30


async def test_zero_quote_is_bad_data(clock: FakeClock) -> None:
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(json=load("finnhub", "quote_unknown.json"))
        async with make_client("finnhub") as client:
            with pytest.raises(BadData):
                await adapter(client, clock).get_quotes(["ZZZZ"])


async def test_token_sent_as_header_not_recorded(clock: FakeClock, tmp_path: Path) -> None:
    recorder = Recorder(tmp_path, clock, "finnhub", secrets=[FAKE_FINNHUB])
    with respx.mock() as mock:
        route = mock.get(FINNHUB_QUOTE).respond(json=load("finnhub", "quote_NVDA.json"))
        async with make_client("finnhub", settings(), recorder) as client:
            await adapter(client, clock).get_quotes(["NVDA"])
    sent = route.calls.last.request
    assert sent.headers["X-Finnhub-Token"] == FAKE_FINNHUB
    assert "token" not in str(sent.url).lower()
    files = list(tmp_path.rglob("*.jsonl"))
    assert len(files) == 1
    text = files[0].read_text()
    assert '"symbol"' in text and "NVDA" in text
    assert FAKE_FINNHUB not in text
    assert "x-finnhub-token" not in text.lower()


async def test_connect_error_is_recorded_and_transient(clock: FakeClock, tmp_path: Path) -> None:
    recorder = Recorder(tmp_path, clock, "finnhub")
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).mock(side_effect=httpx.ConnectError("no route"))
        async with make_client("finnhub", recorder=recorder) as client:
            with pytest.raises(TransientError) as info:
                await adapter(client, clock).get_quotes(["NVDA"])
    assert info.value.is_connect
    assert '"error": "ConnectError"' in next(tmp_path.rglob("*.jsonl")).read_text()


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [(500, "oops", TransientError), (401, "{}", ProviderError), (200, "not json", BadData)],
)
async def test_error_mapping(clock: FakeClock, status: int, body: str, error: type) -> None:
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(status, text=body)
        async with make_client("finnhub") as client:
            with pytest.raises(error):
                await adapter(client, clock).get_quotes(["NVDA"])


async def test_old_timestamp_in_session_is_stale(clock: FakeClock) -> None:
    clock.advance(600)  # quote t is now 10 min old in the regular session
    with respx.mock() as mock:
        mock.get(FINNHUB_QUOTE).respond(json=load("finnhub", "quote_NVDA.json"))
        async with make_client("finnhub") as client:
            with pytest.raises(StaleData) as info:
                await adapter(client, clock).get_quotes(["NVDA"])
    assert [q.price for q in info.value.data] == [182.5]


async def test_future_timestamp_rejected(clock: FakeClock) -> None:
    with respx.mock() as mock:
        future = datetime(2026, 12, 17, 15, 10, tzinfo=UTC)
        mock.get(FINNHUB_QUOTE).respond(json=finnhub_body(100.0, 99.0, future))
        async with make_client("finnhub") as client:
            with pytest.raises(BadData):
                await adapter(client, clock).get_quotes(["NVDA"])


async def test_quote_only_no_bars(clock: FakeClock) -> None:
    async with make_client("finnhub") as client:
        p = adapter(client, clock)
        assert p.capabilities == {Capability.QUOTE}
        with pytest.raises(ProviderError):
            await p.get_bars("NVDA", T, T)


class _CountingLimiter:
    def __init__(self) -> None:
        self.entered = 0

    async def __aenter__(self) -> None:
        self.entered += 1

    async def __aexit__(self, *exc: object) -> None:
        return None


async def test_limiter_counts_every_http_call(clock: FakeClock) -> None:
    """Review #16 item 9: a 5-ticker poll is 5 Finnhub calls against the shared key."""
    limiter = _CountingLimiter()

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=finnhub_body(100.0, 99.0, clock.now()))

    with respx.mock() as mock:
        route = mock.get(FINNHUB_QUOTE).mock(side_effect=answer)
        async with make_client("finnhub") as client:
            p = FinnhubPrice(client, FAKE_FINNHUB, clock=clock, calendar=CAL, limiter=limiter)
            await p.get_quotes(["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"])
    assert route.call_count == limiter.entered == 5
