"""A pretend internet for the go-live tests: every host answers what the test says."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import httpx

from newsengine.config import SECRET_FIELDS, Settings
from newsengine.golive.checks import Net

NOW = datetime(2026, 12, 17, 15, 30, tzinfo=UTC)
# made-up values, each with a part that is easy to look for in the output
KEYS = {name: f"zzsecret-{name}" for name in SECRET_FIELDS}
KEYS["sec_user_agent"] = "NewsEngine Zzsecret Person zzsecret@example.org"
KEYS["mongodb_uri"] = "mongodb://me:zzsecret-mongo@127.0.0.1:9/"  # pragma: allowlist secret
HOSTS = {
    "Alpaca": "data.alpaca.markets",
    "Finnhub": "finnhub.io",
    "SEC filings": "data.sec.gov",
    "Claude": "api.anthropic.com",
    "Massive": "api.massive.com",
    "Company feeds": "feeds.example.org",
}
FEED = (
    '<rss version="2.0"><channel><title>t</title><item><title>News</title>'
    "<link>https://example.org/a</link></item></channel></rss>"
)


def settings(**changes: str | None) -> Settings:
    keys = {**KEYS, "mongodb_uri": None, **changes}
    tickers = [
        {
            "symbol": "NVDA",
            "company": "NVIDIA",
            "cik": "0001045810",
            "ir_feeds": ["https://feeds.example.org/nvda.xml"],
        }
    ]
    return Settings(_env_file=None, tickers=tickers, **keys)  # type: ignore[call-arg, arg-type]


def good(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host == HOSTS["Alpaca"]:
        snap = {
            "latestTrade": {"p": 180.0, "t": "2026-12-17T15:29:30Z"},
            "prevDailyBar": {"c": 178.5, "t": "2026-12-16T05:00:00Z"},
        }
        symbols = request.url.params["symbols"].split(",")
        return httpx.Response(200, json=dict.fromkeys(symbols, snap))
    if host == HOSTS["Finnhub"]:
        return httpx.Response(200, json={"c": 180.0, "pc": 178.5, "t": int(NOW.timestamp())})
    if host == HOSTS["Massive"]:
        return httpx.Response(200, json={"results": []})
    if host == HOSTS["Company feeds"]:
        return httpx.Response(200, text=FEED)
    return httpx.Response(200, json={"id": "ok", "filings": {}})


class At:
    """A clock that stands at one moment and never really waits."""

    def __init__(self, now: datetime = NOW) -> None:
        self.t = now
        self.slept = 0.0

    def now(self) -> datetime:
        return self.t

    def wall(self) -> float:
        return self.t.timestamp()

    def mono(self) -> float:
        return self.slept

    async def sleep(self, seconds: float) -> None:
        self.slept += seconds

    async def wait_for[T](self, aw: object, timeout: float) -> T:
        return await aw  # type: ignore[misc, no-any-return]


def net(handler: Callable[[httpx.Request], httpx.Response] = good) -> Net:
    return Net(clock=At(), transport=httpx.MockTransport(handler))
