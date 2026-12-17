"""ReplayTransport: latest recorded answer at or before Clock time (ARCH 7.4) [D-14, O-06]."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from newsengine.clock import FakeClock
from newsengine.recording.recorder import Recorder
from newsengine.recording.replay import ReplayTransport, load_lines
from newsengine.reliability.errors import RateLimited, TransientError, classify_http

URL = "https://finnhub.io/api/v1/quote"


def _record(tmp_path: Path, at: datetime, status: int, body: str, **kw) -> None:  # type: ignore[no-untyped-def]
    clock = FakeClock(at)
    Recorder(tmp_path, clock, "finnhub").record_exchange(
        method="GET",
        url=URL,
        params={"symbol": "NVDA", "token": "will-be-scrubbed"},
        status=status,
        latency_ms=12,
        body=body,
        **kw,
    )


def _client(transport: ReplayTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport)


async def test_returns_latest_known_not_future(tmp_path: Path) -> None:
    _record(tmp_path, datetime(2026, 12, 17, 14, 0, tzinfo=UTC), 200, '{"c": 100}')
    _record(tmp_path, datetime(2026, 12, 17, 14, 5, tzinfo=UTC), 200, '{"c": 105}')
    clock = FakeClock(datetime(2026, 12, 17, 14, 3, tzinfo=UTC))
    transport = ReplayTransport(tmp_path, clock)
    async with _client(transport) as client:
        # the live request carries a token; matching ignores it like the recorder did
        params = {"token": "live-token", "symbol": "NVDA"}
        r = await client.get(URL, params=params)
        assert r.status_code == 200 and r.json() == {"c": 100}
        clock.advance(120)  # 14:05 exactly
        assert (await client.get(URL, params=params)).json() == {"c": 105}
        early = FakeClock(datetime(2026, 12, 17, 13, 59, tzinfo=UTC))
        transport.clock = early
        r = await client.get(URL, params=params)
        assert r.status_code == 503
        assert isinstance(classify_http(r), TransientError)
        # a different symbol was never recorded
        transport.clock = clock
        assert (await client.get(URL, params={"symbol": "AAPL"})).status_code == 503
    assert transport.misses == 2


async def test_replays_recorded_429(tmp_path: Path) -> None:
    _record(
        tmp_path,
        datetime(2026, 12, 17, 14, 0, tzinfo=UTC),
        429,
        "API limit reached",
        resp_headers={"Retry-After": "30"},
    )
    clock = FakeClock(datetime(2026, 12, 17, 14, 1, tzinfo=UTC))
    async with _client(ReplayTransport(tmp_path, clock)) as client:
        r = await client.get(URL, params={"symbol": "NVDA"})
    assert r.status_code == 429 and r.text == "API limit reached"
    err = classify_http(r)
    assert isinstance(err, RateLimited) and err.retry_after == 30


async def test_replays_recorded_transport_error(tmp_path: Path) -> None:
    _record(
        tmp_path,
        datetime(2026, 12, 17, 14, 0, tzinfo=UTC),
        0,
        "",
        error="ConnectTimeout",
    )
    clock = FakeClock(datetime(2026, 12, 17, 14, 1, tzinfo=UTC))
    async with _client(ReplayTransport(tmp_path, clock)) as client:
        with pytest.raises(httpx.ConnectTimeout) as info:
            await client.get(URL, params={"symbol": "NVDA"})
    err = classify_http(info.value)
    assert isinstance(err, TransientError) and err.is_connect


async def test_in_memory_lines_and_provider_filter(tmp_path: Path) -> None:
    lines = [
        {
            "ts": "2026-12-17T14:00:00+00:00",
            "provider": "alpaca",
            "kind": "http",
            "req": {"method": "GET", "url": URL + "?symbol=NVDA", "params": {}},
            "status": 200,
            "body": '{"from": "alpaca"}',
        }
    ]
    clock = FakeClock(datetime(2026, 12, 17, 15, 0, tzinfo=UTC))
    async with _client(ReplayTransport(lines, clock, provider="finnhub")) as client:
        assert (await client.get(URL, params={"symbol": "NVDA"})).status_code == 503
    async with _client(ReplayTransport(lines, clock, provider="alpaca")) as client:
        assert (await client.get(URL, params={"symbol": "NVDA"})).json() == {"from": "alpaca"}
    assert load_lines(lines) == lines


async def test_repeated_params_distinguish_requests(tmp_path: Path) -> None:
    at = datetime(2026, 12, 17, 14, 0, tzinfo=UTC)
    rec = Recorder(tmp_path, FakeClock(at), "alpaca")
    bars = "https://data.alpaca.test/v2/bars"
    rec.record_exchange(
        method="GET", url=bars + "?s=NVDA&s=AAPL", status=200, latency_ms=1, body='{"two": 1}'
    )
    rec.record_exchange(
        method="GET", url=bars + "?s=NVDA", status=200, latency_ms=1, body='{"one": 1}'
    )
    clock = FakeClock(at + timedelta(minutes=1))
    async with _client(ReplayTransport(tmp_path, clock)) as client:
        assert (await client.get(bars + "?s=NVDA&s=AAPL")).json() == {"two": 1}
        assert (await client.get(bars + "?s=NVDA")).json() == {"one": 1}
        assert (await client.get(bars + "?s=AAPL&s=NVDA")).status_code == 503  # order matters
