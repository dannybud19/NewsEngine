"""yfinance adapter with an injected fetch_fn (yfinance does not use httpx) [O-20, O-21, D-16]."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from newsengine.models import BarRes, BreakerState, Session
from newsengine.providers.base import Capability
from newsengine.providers.price import make_price_providers
from newsengine.providers.price.yfinance import PacedOut, YFinancePrice
from newsengine.recording.recorder import Recorder
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import (
    AllProvidersFailed,
    BadData,
    ProviderError,
    RateLimited,
    StaleData,
)
from newsengine.reliability.retry import RetryConfig
from tests.fakes.prices import (
    CAL,
    FAKE_ALPACA_ID,
    FAKE_ALPACA_SEC,
    FAKE_FINNHUB,
    et,
    load,
    settings,
)

PRE = et(2026, 12, 17, 6, 0)  # 06:00 ET


def fixture_fetch(tickers: list[str]) -> dict[str, Any]:
    data: dict[str, Any] = load("yfinance", "quote_pre.json")
    return {t: data[t] for t in tickers if t in data}


async def test_premarket_price_used_in_pre_session() -> None:
    p = YFinancePrice(fixture_fetch, clock=FakeClock(PRE), calendar=CAL)
    [q] = await p.get_quotes(["NVDA"])
    assert q.price == 183.1  # preMarketPrice, not regularMarketPrice
    assert q.session is Session.PRE and q.is_extended
    assert q.observed_at == datetime(2026, 12, 17, 10, 59, tzinfo=UTC)  # preMarketTime
    assert q.prev_close == 178.9 and q.prev_close_date is None  # undated [O-39]
    assert q.source == "yfinance"
    assert Capability.EXTENDED in p.capabilities


async def test_regular_session_uses_regular_price() -> None:
    clock = FakeClock(et(2026, 12, 17, 10, 0))
    info = {
        "regularMarketPrice": 181.0,
        "regularMarketTime": int(clock.now().timestamp()) - 5,
        "preMarketPrice": 183.1,
        "regularMarketPreviousClose": 180.4,
    }
    p = YFinancePrice(lambda t: {"NVDA": info}, clock=clock, calendar=CAL)
    [q] = await p.get_quotes(["NVDA"])
    assert q.price == 181.0 and q.session is Session.REGULAR and not q.is_extended


async def test_missing_extra_disables_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "yfinance", None)  # import yfinance -> ImportError
    p = YFinancePrice(clock=FakeClock(PRE), calendar=CAL)
    assert p.capabilities == frozenset()
    assert not p.enabled
    with pytest.raises(ProviderError):
        await p.get_quotes(["NVDA"])
    cfg = settings()
    assert make_price_providers(cfg, FakeClock(PRE), CAL) == []  # no keys, no extra: no crash


async def test_rate_limit_and_bad_answers_mapped() -> None:
    class YFRateLimitError(Exception):
        pass

    def limited(tickers: list[str]) -> dict[str, Any]:
        raise YFRateLimitError("Too Many Requests. Rate limited.")

    clock = FakeClock(PRE)
    with pytest.raises(RateLimited):
        await YFinancePrice(limited, clock=clock, calendar=CAL).get_quotes(["NVDA"])
    with pytest.raises(BadData):  # no usable price at all
        await YFinancePrice(lambda t: {"NVDA": {}}, clock=clock, calendar=CAL).get_quotes(["NVDA"])


async def test_bars_from_history_fn() -> None:
    t0 = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    rows = [{"t": t0, "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 10}]
    p = YFinancePrice(fixture_fetch, clock=FakeClock(PRE), calendar=CAL, history_fn=lambda *a: rows)
    [bar] = await p.get_bars("NVDA", t0, t0, "5m")
    assert bar.res is BarRes.M5 and bar.c == 1.5 and bar.t == t0


async def test_calls_are_recorded(tmp_path: Path) -> None:
    clock = FakeClock(PRE)
    rec = Recorder(tmp_path, clock, "yfinance")
    p = YFinancePrice(fixture_fetch, clock=clock, calendar=CAL, recorder=rec)
    await p.get_quotes(["NVDA"])
    text = next(tmp_path.rglob("yfinance.jsonl")).read_text()
    assert "yfinance://quote" in text and "preMarketPrice" in text


async def test_factory_builds_chain_in_config_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", FAKE_FINNHUB)
    monkeypatch.setenv("ALPACA_API_KEY_ID", FAKE_ALPACA_ID)
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", FAKE_ALPACA_SEC)
    providers = make_price_providers(
        settings(), FakeClock(PRE), CAL, yf_fetch=fixture_fetch, yf_history=lambda *a: []
    )
    assert [p.name for p in providers] == ["finnhub", "alpaca", "yfinance"]
    for p in providers:
        await p.aclose()


async def test_missing_timestamp_is_never_now() -> None:
    """Review #16 item 5: an untimed price is unknown, not fresh."""
    clock = FakeClock(et(2026, 12, 17, 10, 0))
    info = {"regularMarketPrice": 181.0, "regularMarketPreviousClose": 180.4}
    p = YFinancePrice(lambda t: {"NVDA": info}, clock=clock, calendar=CAL)
    with pytest.raises(StaleData):
        await p.get_quotes(["NVDA"])
    timed = {**info, "regularMarketTime": int(clock.now().timestamp()) - 5}
    clock.advance(300)
    timed["regularMarketTime"] = int(clock.now().timestamp()) - 5
    p2 = YFinancePrice(lambda t: {"NVDA": info, "AAPL": timed}, clock=clock, calendar=CAL)
    assert [q.ticker for q in await p2.get_quotes(["NVDA", "AAPL"])] == ["AAPL"]


async def test_fallback_paced_to_five_minutes() -> None:
    """Review #16 item 9: as the chain's fallback yfinance is asked at most every 5 min, and
    being paced out does not hurt its breaker."""
    clock = FakeClock(et(2026, 12, 17, 6, 0))
    calls: list[int] = []

    def fetch_fn(tickers: list[str]) -> dict[str, Any]:
        calls.append(1)
        info = {"preMarketPrice": 183.1, "preMarketTime": int(clock.now().timestamp()) - 5}
        return {"NVDA": info}

    yf = YFinancePrice(fetch_fn, clock=clock, calendar=CAL)
    chain: FailoverChain[Any] = FailoverChain([yf], clock=clock, retry=RetryConfig(attempts=1))
    for _ in range(6):  # six 60 s polls
        try:
            await chain.call(lambda p: p.get_quotes(["NVDA"]), Capability.QUOTE)
        except AllProvidersFailed as exc:
            assert isinstance(exc.errors["yfinance"], PacedOut)
        clock.advance(60)
    assert len(calls) == 2  # t = 0 and t = 300 s
    assert chain.breakers["yfinance"].state is BreakerState.CLOSED


def test_stopping_does_not_wait_for_a_call_in_progress() -> None:
    """A Yahoo call cannot be cancelled. With ``asyncio.to_thread`` Python waits for it on
    exit, so Ctrl-C took up to 30 s. In its own process, because that is what must end."""
    code = """
import asyncio, time
from newsengine.providers.price.yfinance import in_daemon_thread

async def main():
    call = asyncio.create_task(in_daemon_thread(time.sleep, 60))
    await asyncio.sleep(0.2)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)

asyncio.run(main())
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=30)
