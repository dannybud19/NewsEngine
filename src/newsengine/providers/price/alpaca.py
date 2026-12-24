"""Alpaca market data adapter (IEX feed), the secondary price source (ARCH 7.2) [O-20].

- Quotes: ``GET /v2/stocks/snapshots?symbols=NVDA,AAPL,...&feed=iex``: one call for all five.
  Each symbol maps to ``{latestTrade, latestQuote, minuteBar, dailyBar, prevDailyBar}``. The
  price is ``latestTrade.p`` at ``latestTrade.t``; ``prevDailyBar.c`` is the previous close
  and ``prevDailyBar.t`` dates it, so ``prev_close_date`` is set: Alpaca is the dated source
  that can pin the session reference close [O-39]. ``dailyBar`` is sent along with its date as
  ``day_close``: until the first trade of a new day it is the last close, and
  ``prevDailyBar`` the one before.
- Bars: ``GET /v2/stocks/{symbol}/bars?timeframe=5Min&start&end&feed=iex``, paged with
  ``next_page_token``.
- Keys go in the ``APCA-API-KEY-ID`` / ``APCA-API-SECRET-KEY`` headers (never recorded).
- A symbol with no ``latestTrade`` (or an unreadable one) is skipped, the others are kept.
- IEX only trades 08:00 to 17:00 ET on the free plan: outside that the latest trade is old,
  which :func:`check_quotes` turns into :class:`StaleData` so the chain moves on.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.market.sessions import is_extended
from newsengine.models import BarRes, PriceBar, PriceQuote, Session, ny_date
from newsengine.providers.base import Capability
from newsengine.providers.http import fetch
from newsengine.providers.parsing import parse_ts as _parse_any
from newsengine.providers.price.common import check_quotes
from newsengine.reliability.errors import BadData

log = get_logger(__name__)

BASE_URL = "https://data.alpaca.markets"
TIMEFRAMES = {"1m": "1Min", "5m": "5Min", "1h": "1Hour", "1d": "1Day"}
_MAX_PAGES = 20
_FRACTION = re.compile(r"(\.\d{6})\d+")


def parse_ts(value: Any) -> datetime:
    """RFC 3339 with up to nanoseconds (``2026-12-17T14:59:58.123456789Z``) -> aware UTC."""
    if not isinstance(value, str) or not value:
        raise BadData(f"alpaca: bad timestamp {value!r}")
    try:
        return _parse_any(_FRACTION.sub(r"\1", value.strip()), "rfc3339")
    except ValueError as exc:
        raise BadData(f"alpaca: bad timestamp {value!r}") from exc


class AlpacaPrice:
    name = "alpaca"
    capabilities: frozenset[Capability] = frozenset({Capability.QUOTE, Capability.BARS})

    def __init__(
        self,
        client: httpx.AsyncClient,
        key_id: str,
        secret: str,
        *,
        clock: Clock,
        calendar: MarketCalendar,
        feed: str = "iex",
        stale_after_s: float = 180.0,
        extended_stale_after_s: float = 1800.0,
        base_url: str = BASE_URL,
    ) -> None:
        self.client = client
        self._headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
        self.clock = clock
        self.calendar = calendar
        self.feed = feed
        self.stale_after_s = stale_after_s
        self.extended_stale_after_s = extended_stale_after_s
        self.base_url = base_url.rstrip("/")

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        resp = await fetch(
            self.client,
            f"{self.base_url}{path}",
            params=params,
            headers=self._headers,
            now=self.clock.now(),
        )
        try:
            return resp.json()
        except ValueError as exc:
            raise BadData(f"alpaca: malformed JSON: {exc}", provider=self.name) from exc

    # ------------------------------------------------------------ quotes
    def parse_snapshots(self, body: Any, tickers: Sequence[str]) -> list[PriceQuote]:
        if not isinstance(body, dict):
            raise BadData("alpaca: expected an object of snapshots", provider=self.name)
        # the multi-symbol endpoint answers {SYM: snapshot}; tolerate {"snapshots": {...}}
        snaps = body.get("snapshots", body)
        now = self.clock.now()
        session = self.calendar.session_at(now)
        out: list[PriceQuote] = []
        for ticker in tickers:
            snap = snaps.get(ticker)
            if not isinstance(snap, dict):
                continue
            trade = snap.get("latestTrade")
            prev = snap.get("prevDailyBar") or {}
            daily = snap.get("dailyBar") or {}
            if not isinstance(trade, dict) or not trade.get("t"):
                # one symbol without a trade must not sink the batch [review #16 item 6]
                log.info("alpaca.symbol_skipped", ticker=ticker, reason="no latestTrade")
                continue
            try:
                price = float(trade.get("p") or 0)
                observed = parse_ts(trade.get("t"))
                pc = float(prev.get("c") or 0)
                pc_date = ny_date(parse_ts(prev["t"])) if pc > 0 and prev.get("t") else None
                dc = float(daily.get("c") or 0)
                dc_date = ny_date(parse_ts(daily["t"])) if dc > 0 and daily.get("t") else None
            except (TypeError, ValueError, BadData) as exc:
                log.warning("alpaca.symbol_skipped", ticker=ticker, reason=str(exc))
                continue
            if price <= 0:
                continue
            out.append(
                PriceQuote(
                    ticker=ticker,
                    price=price,
                    prev_close=pc if pc > 0 else None,
                    prev_close_date=pc_date,
                    day_close=dc if dc_date is not None else None,
                    day_close_date=dc_date,
                    observed_at=observed,
                    fetched_at=now,
                    source=self.name,
                    session=session,
                    is_extended=is_extended(session),
                )
            )
        return out

    async def get_quotes(self, tickers: Sequence[str]) -> list[PriceQuote]:
        body = await self._get(
            "/v2/stocks/snapshots", {"symbols": ",".join(tickers), "feed": self.feed}
        )
        return check_quotes(
            self.parse_snapshots(body, tickers),
            now=self.clock.now(),
            calendar=self.calendar,
            stale_after_s=self.stale_after_s,
            extended_stale_after_s=self.extended_stale_after_s,
            provider=self.name,
        )

    # ------------------------------------------------------------ bars
    async def get_bars(
        self, ticker: str, start: datetime, end: datetime, res: str = "5m"
    ) -> list[PriceBar]:
        if res not in TIMEFRAMES:
            raise ValueError(f"unsupported resolution {res!r}")
        params = {
            "timeframe": TIMEFRAMES[res],
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": end.isoformat().replace("+00:00", "Z"),
            "feed": self.feed,
            "limit": "10000",
            "adjustment": "raw",
        }
        bars: list[PriceBar] = []
        for _ in range(_MAX_PAGES):
            body = await self._get(f"/v2/stocks/{ticker}/bars", params)
            if not isinstance(body, dict):
                raise BadData("alpaca: expected an object of bars", provider=self.name)
            for row in body.get("bars") or []:
                try:
                    bars.append(
                        PriceBar(
                            symbol=ticker,
                            res=BarRes(res),
                            t=parse_ts(row["t"]),
                            o=float(row["o"]),
                            h=float(row["h"]),
                            l=float(row["l"]),
                            c=float(row["c"]),
                            v=float(row.get("v") or 0),
                            n=int(row.get("n") or 0),
                            # Alpaca daily bars are regular-session bars: they may seed the
                            # reference close (PriceBook.seed_close_bar)
                            session=Session.REGULAR if res == "1d" else None,
                        )
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise BadData(f"alpaca: bad bar {row!r}: {exc}", provider=self.name) from exc
            token = body.get("next_page_token")
            if not token:
                break
            params = {**params, "page_token": str(token)}
        return bars

    async def aclose(self) -> None:
        await self.client.aclose()
