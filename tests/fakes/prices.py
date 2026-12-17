"""Helpers for the P3 price tests: fixtures, provider bodies, quotes and New York times."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import httpx

from newsengine.clock import FakeClock
from newsengine.config import Settings
from newsengine.market.calendar import NY, StaticCalendar
from newsengine.market.sessions import is_extended
from newsengine.models import PriceQuote
from newsengine.prices.book import PriceBook
from newsengine.prices.service import PriceService
from newsengine.providers.http import make_client
from newsengine.providers.price.alpaca import AlpacaPrice
from newsengine.providers.price.finnhub import FinnhubPrice
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.retry import RetryConfig
from tests.conftest import REPO_ROOT

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "recorded"
FINNHUB_QUOTE = "https://finnhub.io/api/v1/quote"
ALPACA_SNAPSHOTS = "https://data.alpaca.markets/v2/stocks/snapshots"
TICKERS = ["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"]
CAL = StaticCalendar()
# placeholder credentials for offline tests (not real keys)
FAKE_FINNHUB = "fake-finnhub-value-0001"
FAKE_ALPACA_ID = "fake-alpaca-id-0001"
FAKE_ALPACA_SEC = "fake-alpaca-sec-0001"
NO_WAIT_RETRY = RetryConfig(wait_multiplier_s=0.0)  # 3 attempts, no backoff sleeps


def load(provider: str, name: str) -> Any:
    return json.loads((FIXTURES / provider / name).read_text())


def et(y: int, m: int, d: int, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    """A New York wall time as aware UTC."""
    return datetime(y, m, d, hh, mm, ss, tzinfo=NY).astimezone(UTC)


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def quote(
    price: float,
    at: datetime,
    *,
    src: str = "finnhub",
    pc: float | None = None,
    pc_date: date | None = None,
    observed: datetime | None = None,
    ticker: str = "NVDA",
) -> PriceQuote:
    session = CAL.session_at(at)
    return PriceQuote(
        ticker=ticker,
        price=price,
        prev_close=pc,
        prev_close_date=pc_date,
        observed_at=observed or at,
        fetched_at=at,
        source=src,
        session=session,
        is_extended=is_extended(session),
    )


def finnhub_body(c: float, pc: float, t: datetime) -> dict[str, Any]:
    return {
        "c": c,
        "d": c - pc,
        "dp": (c - pc) / pc * 100,
        "h": c,
        "l": pc,
        "o": pc,
        "pc": pc,
        "t": int(t.timestamp()),
    }


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def alpaca_snap(price: float, trade_t: datetime, prev_close: float, prev_day: date) -> dict:  # type: ignore[type-arg]
    prev_t = datetime(prev_day.year, prev_day.month, prev_day.day, tzinfo=NY)
    return {
        "latestTrade": {"t": iso(trade_t), "x": "V", "p": price, "s": 100, "c": ["@"], "z": "C"},
        "latestQuote": {"t": iso(trade_t), "ap": price + 0.01, "bp": price - 0.01},
        "minuteBar": {"t": iso(trade_t), "o": price, "h": price, "l": price, "c": price, "v": 1},
        "dailyBar": {"t": iso(trade_t), "o": price, "h": price, "l": price, "c": price, "v": 1},
        "prevDailyBar": {
            "t": iso(prev_t),
            "o": prev_close,
            "h": prev_close,
            "l": prev_close,
            "c": prev_close,
            "v": 1,
        },
    }


def build_service(
    clock: FakeClock,
    *,
    cfg: Settings | None = None,
    cross_check_every: int = 0,
    frozen_polls: int = 5,
    on_event: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[PriceService, FailoverChain[Any], PriceBook]:
    cfg = cfg or settings()
    finnhub = FinnhubPrice(
        make_client("finnhub", transport=transport), FAKE_FINNHUB, clock=clock, calendar=CAL
    )
    alpaca = AlpacaPrice(
        make_client("alpaca", transport=transport),
        FAKE_ALPACA_ID,
        FAKE_ALPACA_SEC,
        clock=clock,
        calendar=CAL,
    )
    chain: FailoverChain[Any] = FailoverChain([finnhub, alpaca], clock=clock, retry=NO_WAIT_RETRY)
    book = PriceBook(CAL, cfg, clock=clock)
    service = PriceService(
        chain,
        clock,
        book,
        cross_check_every=cross_check_every,
        frozen_polls=frozen_polls,
        on_event=on_event,
    )
    return service, chain, book
