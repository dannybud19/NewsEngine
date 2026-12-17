"""Recorder: JSONL per provider per UTC day, secrets and User-Agent scrubbed
(ARCH 7.4) [D-14, O-32, O-45]."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from newsengine.clock import FakeClock
from newsengine.config import Settings
from newsengine.recording.recorder import REDACTED_UA, Recorder, secret_values

FAKE_KEY = "fake-finnhub-key-0000"  # pragma: allowlist secret
FAKE_ALPACA_ID = "fake-alpaca-id-0000"  # pragma: allowlist secret
FAKE_ALPACA_SECRET = "fake-alpaca-secret-0000"  # pragma: allowlist secret
SEC_UA = "NewsEngine Jane Doe jane@example.com"


@pytest.fixture
def settings(clean_env: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        finnhub_api_key=FAKE_KEY,
        alpaca_api_key_id=FAKE_ALPACA_ID,
        alpaca_api_secret_key=FAKE_ALPACA_SECRET,
        sec_user_agent=SEC_UA,
    )


def _lines(path: Path) -> list[dict]:  # type: ignore[type-arg]
    return [json.loads(x) for x in path.read_text().splitlines()]


async def test_secrets_scrubbed(tmp_path: Path, fake_clock: FakeClock, settings: Settings) -> None:
    rec = Recorder(tmp_path, fake_clock, "finnhub", secrets=secret_values(settings))

    def handler(request: httpx.Request) -> httpx.Response:
        # a body that (badly) echoes a key and the user agent back
        return httpx.Response(200, json={"c": 101.5, "echo": FAKE_KEY, "ua": SEC_UA})

    headers = {
        "X-Finnhub-Token": FAKE_KEY,
        "APCA-API-KEY-ID": FAKE_ALPACA_ID,
        "APCA-API-SECRET-KEY": FAKE_ALPACA_SECRET,
        "Authorization": f"Bearer {FAKE_KEY}",
        "User-Agent": SEC_UA,
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), event_hooks=rec.event_hooks(), headers=headers
    ) as client:
        resp = await client.get(f"https://finnhub.io/api/v1/quote?token={FAKE_KEY}&symbol=NVDA")
        assert resp.json()["c"] == 101.5  # the hook leaves the response usable
        await client.get(
            "https://finnhub.io/api/v1/quote", params={"token": "abc", "symbol": "AAPL"}
        )

    path = rec.path_for(fake_clock.now())
    raw = path.read_text()
    for forbidden in (
        FAKE_KEY,
        FAKE_ALPACA_ID,
        FAKE_ALPACA_SECRET,
        SEC_UA,
        "Jane Doe",
        "jane@example.com",
        "token=",
        '"token"',
        "abc",
        "X-Finnhub-Token",
        "x-finnhub-token",
        "APCA-API-KEY-ID",
        "apca-api-key-id",
        "Authorization",
        "authorization",
    ):
        assert forbidden not in raw, forbidden
    first, second = _lines(path)
    assert first["req"]["params"] == [["symbol", "NVDA"]]
    assert second["req"]["params"] == [["symbol", "AAPL"]]
    assert first["req"]["url"] == "https://finnhub.io/api/v1/quote"
    assert first["req"]["headers"] == {"user-agent": REDACTED_UA}
    assert first["status"] == 200 and first["provider"] == "finnhub"


def test_scrub_direct(tmp_path: Path, fake_clock: FakeClock) -> None:
    rec = Recorder(tmp_path, fake_clock, "massive")
    url, params, headers = rec.scrub(
        "https://api.example.com/v2/reference/news?apiKey=k1&ticker=NVDA",
        {"limit": 10, "api_key": "k2"},  # pragma: allowlist secret
        {"User-Agent": "anything", "Accept": "application/json"},
    )
    assert url == "https://api.example.com/v2/reference/news"
    assert params == [("limit", "10"), ("ticker", "NVDA")]
    assert headers == {"user-agent": REDACTED_UA}


def test_secret_values_includes_sec_user_agent(settings: Settings) -> None:
    values = secret_values(settings)
    assert SEC_UA in values and FAKE_KEY in values
    rec = Recorder.from_settings(settings, FakeClock(datetime(2026, 12, 17, tzinfo=UTC)), "edgar")
    assert rec.provider == "edgar"


async def test_records_errors_and_latency(tmp_path: Path, fake_clock: FakeClock) -> None:
    rec = Recorder(tmp_path, fake_clock, "finnhub")
    statuses = iter([429, 500])

    async def handler(request: httpx.Request) -> httpx.Response:
        fake_clock.advance(0.25)  # 250 ms of fake latency
        code = next(statuses)
        headers = {"Retry-After": "30"} if code == 429 else {}
        return httpx.Response(code, headers=headers, text="slow down")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), event_hooks=rec.event_hooks()
    ) as client:
        await client.get("https://finnhub.io/api/v1/quote?symbol=NVDA")
        await client.get("https://finnhub.io/api/v1/quote?symbol=NVDA")
        request = client.build_request("GET", "https://finnhub.io/api/v1/quote?symbol=MSFT")
        await rec.on_request(request)
        rec.record_exception(request, httpx.ConnectTimeout("timed out"))

    lines = _lines(rec.path_for(fake_clock.now()))
    assert [ln["status"] for ln in lines] == [429, 500, None]
    assert lines[0]["resp_headers"]["retry-after"] == "30"
    assert lines[0]["latency_ms"] == 250.0
    assert lines[2]["kind"] == "error" and lines[2]["error"] == "ConnectTimeout"


def test_one_file_per_provider_per_utc_day(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 17, 23, 59, 30, tzinfo=UTC))
    fin = Recorder(tmp_path, clock, "finnhub")
    alp = Recorder(tmp_path, clock, "alpaca")
    for rec in (fin, alp, fin):
        rec.record_exchange(
            method="get", url="https://x.test/q", status=200, latency_ms=1, body="{}"
        )
    clock.advance(timedelta(seconds=60).total_seconds())
    fin.record_exchange(method="GET", url="https://x.test/q", status=200, latency_ms=1, body="{}")
    files = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.jsonl"))
    assert files == [
        "2026-12-17/alpaca.jsonl",
        "2026-12-17/finnhub.jsonl",
        "2026-12-18/finnhub.jsonl",
    ]
    assert len(_lines(tmp_path / "2026-12-17" / "finnhub.jsonl")) == 2


@pytest.mark.parametrize(
    "name",
    [
        "api-key",
        "API-KEY",
        "x-api-key",
        "X_API_KEY",
        "api_token",
        "apiToken",
        "Api-Token",
        "apikey",
        "apiKey",
        "TOKEN",
        "access_token",
        "auth-token",
    ],
)
def test_key_like_param_variants_dropped(tmp_path: Path, fake_clock: FakeClock, name: str) -> None:
    rec = Recorder(tmp_path, fake_clock, "p")
    _, params, _ = rec.scrub(f"https://x.test/q?{name}=s3cr3tvalue&symbol=NVDA")
    assert params == [("symbol", "NVDA")]
    rec.record_exchange(
        method="GET", url=f"https://x.test/q?{name}=s3cr3tvalue", status=200, latency_ms=1, body=""
    )
    assert "s3cr3tvalue" not in rec.path_for(fake_clock.now()).read_text()


def test_repeated_params_kept_in_order(tmp_path: Path, fake_clock: FakeClock) -> None:
    rec = Recorder(tmp_path, fake_clock, "alpaca")
    _, params, _ = rec.scrub("https://x.test/bars?symbols=NVDA&symbols=AAPL&feed=iex&token=t1")
    assert params == [("feed", "iex"), ("symbols", "NVDA"), ("symbols", "AAPL")]
