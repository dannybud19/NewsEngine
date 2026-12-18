"""FakeMarket: an httpx transport playing a scripted market for full-engine tests (P8a).

It answers the real adapters' requests from scripted price paths and news, by clock time:

- Finnhub ``/quote`` (price now, undated ``pc``) and ``/company-news`` (items published by now)
- Finnhub ``/news`` market feeds (empty)
- Alpaca ``/v2/stocks/snapshots`` (latest trade now, dated ``prevDailyBar``) and
  ``/v2/stocks/{sym}/bars`` (5-minute bars during sessions)

Moves are percentages against ``base`` (the close before the first scripted day), as a step
function: the last ``(time, move)`` at or before ``t``. ``down`` (or a ``down_windows``
entry) makes every request raise ``httpx.ConnectError``, like a laptop with no Wi-Fi.
"""

from __future__ import annotations

import bisect
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx

from newsengine.clock import Clock
from newsengine.config import Settings
from newsengine.market.calendar import NY, MarketCalendar, StaticCalendar
from newsengine.models import Session, ny_date
from tests.fakes.prices import FAKE_ALPACA_ID, FAKE_ALPACA_SEC, FAKE_FINNHUB

TICKERS = ["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"]
BASE = {"NVDA": 180.0, "AAPL": 250.0, "MSFT": 480.0, "GOOGL": 300.0, "AMZN": 230.0}
FAKE_KEYS = {  # the P3 test fakes (tests/fakes/prices.py), not real keys
    "finnhub_api_key": FAKE_FINNHUB,
    "alpaca_api_key_id": FAKE_ALPACA_ID,
    "alpaca_api_secret_key": FAKE_ALPACA_SEC,
}


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def et(y: int, m: int, d: int, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    """A New York wall time as aware UTC."""
    return datetime(y, m, d, hh, mm, ss, tzinfo=NY).astimezone(UTC)


def uk(y: int, m: int, d: int, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    from zoneinfo import ZoneInfo

    return datetime(y, m, d, hh, mm, ss, tzinfo=ZoneInfo("Europe/London")).astimezone(UTC)


def engine_settings(**overrides: Any) -> Settings:
    """Settings for full-engine tests: Finnhub + Alpaca prices, Finnhub news only, no
    enrichment, no recording, the lexical embedder."""
    base: dict[str, Any] = {
        **FAKE_KEYS,
        "app": {"record": False, "state_dir": "unused"},
        "providers": {
            "price": {"chain": ["finnhub", "alpaca"]},
            "news": {"primaries": [], "media_chain": ["finnhub_news"], "enrichers": []},
        },
        "clustering": {"embedder": "hashing"},
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k] = _merge(base[k], v)
        else:
            base[k] = v
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@dataclass(frozen=True)
class FakeNews:
    ticker: str
    published_at: datetime
    headline: str
    url: str
    source: str
    summary: str = ""
    id: int = 0

    def raw(self) -> dict[str, Any]:
        return {
            "category": "company",
            "datetime": int(self.published_at.timestamp()),
            "headline": self.headline,
            "id": self.id,
            "image": "",
            "related": self.ticker,
            "source": self.source,
            "summary": self.summary,
            "url": self.url,
        }


class FakeMarket:
    def __init__(
        self,
        clock: Clock,
        calendar: MarketCalendar | None = None,
        *,
        base: dict[str, float] | None = None,
    ) -> None:
        self.clock = clock
        self.calendar = calendar or StaticCalendar()
        self.base = dict(base or BASE)
        self.paths: dict[str, tuple[list[datetime], list[float]]] = {}
        self.news: list[FakeNews] = []
        self.down = False
        self.down_windows: list[tuple[datetime, datetime]] = []
        self.calls: Counter[str] = Counter()
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    # ------------------------------------------------------------ script
    def set_move(self, ticker: str, at: datetime, move_pct: float) -> None:
        times, moves = self.paths.setdefault(ticker, ([], []))
        i = bisect.bisect_right(times, at)
        times.insert(i, at)
        moves.insert(i, move_pct)

    def path(self, ticker: str, points: list[tuple[datetime, float]]) -> None:
        for at, m in points:
            self.set_move(ticker, at, m)

    def add_news(self, item: FakeNews) -> None:
        nid = item.id or 9_000_000 + len(self.news) + 1
        self.news.append(
            FakeNews(
                item.ticker,
                item.published_at,
                item.headline,
                item.url,
                item.source,
                item.summary,
                nid,
            )
        )

    def move(self, ticker: str, t: datetime) -> float:
        times, moves = self.paths.get(ticker, ([], []))
        i = bisect.bisect_right(times, t)
        return moves[i - 1] if i else 0.0

    def price(self, ticker: str, t: datetime) -> float:
        return round(self.base[ticker] * (1 + self.move(ticker, t) / 100.0), 4)

    def prev_close(self, ticker: str, t: datetime) -> tuple[float, datetime]:
        """Close of the regular session before ``t``'s session day, and its time."""
        day = self.calendar.session_day(t)
        start = datetime(day.year, day.month, day.day, 4, 0, tzinfo=NY)
        close = self.calendar.previous_regular_close(start)
        return self.price(ticker, close - timedelta(seconds=1)), close

    def is_down(self, t: datetime) -> bool:
        return self.down or any(a <= t < b for a, b in self.down_windows)

    # ------------------------------------------------------------ HTTP
    def handle(self, request: httpx.Request) -> httpx.Response:
        now = self.clock.now()
        path = request.url.path
        self.calls[f"{request.url.host}{path}"] += 1
        self.requests.append(request)
        if self.is_down(now):
            raise httpx.ConnectError("network is down (fake)", request=request)
        q = {k: v[-1] for k, v in parse_qs(request.url.query.decode()).items()}
        host = request.url.host
        if host == "finnhub.io" and path == "/api/v1/quote":
            return self._json(self._finnhub_quote(q["symbol"], now))
        if host == "finnhub.io" and path == "/api/v1/company-news":
            return self._json(self._company_news(q, now))
        if host == "finnhub.io" and path == "/api/v1/news":
            return self._json([])
        if host == "data.alpaca.markets" and path == "/v2/stocks/snapshots":
            syms = q.get("symbols", "").split(",")
            return self._json({s: self._alpaca_snap(s, now) for s in syms if s in self.base})
        if host == "data.alpaca.markets" and path.endswith("/bars"):
            sym = path.split("/")[3]
            return self._json(self._bars(sym, q, now))
        return httpx.Response(404, json={"error": "not scripted"})

    @staticmethod
    def _json(body: Any) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(body).encode())

    def _finnhub_quote(self, sym: str, now: datetime) -> dict[str, Any]:
        c = self.price(sym, now)
        pc, _ = self.prev_close(sym, now)
        return {
            "c": c,
            "d": round(c - pc, 4),
            "dp": round((c - pc) / pc * 100, 4),
            "h": c,
            "l": c,
            "o": pc,
            "pc": pc,
            "t": int(now.timestamp()),
        }

    def _alpaca_snap(self, sym: str, now: datetime) -> dict[str, Any]:
        p = self.price(sym, now)
        pc, close = self.prev_close(sym, now)
        d = ny_date(close)
        prev_t = datetime(d.year, d.month, d.day, tzinfo=NY)
        return {
            "latestTrade": {"t": iso(now), "x": "V", "p": p, "s": 100},
            "prevDailyBar": {"t": iso(prev_t), "o": pc, "h": pc, "l": pc, "c": pc, "v": 1},
        }

    def _bars(self, sym: str, q: dict[str, str], now: datetime) -> dict[str, Any]:
        start = datetime.fromisoformat(q["start"].replace("Z", "+00:00"))
        end = min(datetime.fromisoformat(q["end"].replace("Z", "+00:00")), now)
        step = timedelta(minutes=5)
        t = start.replace(second=0, microsecond=0)
        t += timedelta(minutes=(-t.minute) % 5)
        bars = []
        while t + step <= end:
            if self.calendar.session_at(t) is not Session.CLOSED:
                c = self.price(sym, t + step - timedelta(seconds=1))
                o = self.price(sym, t)
                bars.append(
                    {
                        "t": iso(t),
                        "o": o,
                        "h": max(o, c),
                        "l": min(o, c),
                        "c": c,
                        "v": 1000,
                        "n": 10,
                    }
                )
            t += step
        return {"bars": bars, "symbol": sym, "next_page_token": None}

    def _company_news(self, q: dict[str, str], now: datetime) -> list[dict[str, Any]]:
        sym = q.get("symbol", "")
        lo, hi = q.get("from", "0000-01-01"), q.get("to", "9999-12-31")
        out = []
        for n in self.news:
            day = ny_date(n.published_at).isoformat()
            if n.ticker == sym and n.published_at <= now and lo <= day <= hi:
                out.append(n.raw())
        return sorted(out, key=lambda r: -r["datetime"])


# ---------------------------------------------------------------- engine helpers
def make_engine(
    clock: Clock,
    market: FakeMarket,
    *,
    store: Any = None,
    cfg: Settings | None = None,
    state_dir: Any = None,
    summariser: Any = None,
    event_log: Any = None,
    localdb: Any = None,
) -> Any:
    """A full Engine on the fake market: in-memory store, memory event log, the lexical
    embedder and the scripted FakeSummariser."""
    from newsengine.bus.log import MemoryEventLog
    from newsengine.cluster.embedder import HashingEmbedder
    from newsengine.engine.pipeline import Engine
    from newsengine.store.memory import InMemoryStore
    from newsengine.summarise import FakeSummariser

    cfg = cfg or engine_settings()
    # Serve-mode retention runs even with capture off. A relative directory (the default,
    # or the one config.toml sets when tests run from the repo root) would resolve to the
    # owner's real recordings, so it moves inside the test's temporary state tree.
    # Retention fixtures pass an absolute temporary path, which is kept.
    if state_dir is not None and not Path(cfg.app.recordings_dir).is_absolute():
        app = cfg.app.model_copy(update={"recordings_dir": str(Path(state_dir) / "recordings")})
        cfg = cfg.model_copy(update={"app": app})
    return Engine.build(
        cfg,
        clock,
        store if store is not None else InMemoryStore(),
        transport=market.transport,
        summariser=summariser or FakeSummariser(clock=clock),
        embedder=HashingEmbedder(),
        event_log=event_log or MemoryEventLog(),
        state_dir=state_dir,
        localdb=localdb,
    )


async def bus_events(engine: Any, *types: str) -> list[Any]:
    """Every event the engine published (from its event log), optionally by type."""
    found = await engine.event_log.since(0) or []
    return [e for e in found if not types or e.type in types]
