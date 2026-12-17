"""yfinance adapter, the extended-hours filler (ARCH 7.2) [O-20, O-21, D-16].

yfinance does not use httpx, so respx cannot mock it: the adapter takes an injectable
``fetch_fn(tickers) -> {symbol: info_dict}`` (and ``history_fn`` for bars). The default
functions import ``yfinance`` lazily (optional extra ``yahoo``) and run in a worker thread.
If the extra is missing the provider reports no capabilities, logs one line, and the chain
simply skips it (no crash, D-02).

Info fields used: ``regularMarketPrice``/``regularMarketTime``, ``preMarketPrice``/
``preMarketTime``, ``postMarketPrice``/``postMarketTime``, ``regularMarketPreviousClose``
(undated: a cross-check only, never the pinned reference) [O-39].

With a :class:`Recorder`, every call is written in the same JSONL format as HTTP exchanges
(``yfinance://quote``) so replays see the same answers.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.market.sessions import is_extended
from newsengine.models import BarRes, PriceBar, PriceQuote, Session
from newsengine.providers.base import Capability
from newsengine.providers.price.common import check_quotes
from newsengine.recording.recorder import Recorder
from newsengine.reliability.errors import BadData, ProviderError, RateLimited, classify_http

log = get_logger(__name__)

FetchFn = Callable[[list[str]], Mapping[str, Mapping[str, Any]]]
HistoryFn = Callable[[str, datetime, datetime, str], Sequence[Mapping[str, Any]]]
ALL_CAPS = frozenset({Capability.QUOTE, Capability.BARS, Capability.EXTENDED})
INTERVALS = {"1m": "1m", "5m": "5m", "1h": "60m", "1d": "1d"}


def _default_fns() -> tuple[FetchFn, HistoryFn] | None:
    try:
        import yfinance as yf
    except ImportError:
        return None

    def fetch(tickers: list[str]) -> dict[str, dict[str, Any]]:
        handle = yf.Tickers(" ".join(tickers))
        return {t: dict(handle.tickers[t].info) for t in tickers}

    def history(ticker: str, start: datetime, end: datetime, res: str) -> list[dict[str, Any]]:
        frame = yf.Ticker(ticker).history(
            start=start, end=end, interval=INTERVALS[res], prepost=True, auto_adjust=False
        )
        rows: list[dict[str, Any]] = []
        for idx, row in frame.iterrows():
            rows.append(
                {
                    "t": idx.to_pydatetime(),
                    "o": row["Open"],
                    "h": row["High"],
                    "l": row["Low"],
                    "c": row["Close"],
                    "v": row["Volume"],
                }
            )
        return rows

    return fetch, history


def _epoch(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(seconds, UTC) if seconds > 0 else None


def _positive(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _map_error(exc: BaseException, now: datetime) -> ProviderError:
    if "ratelimit" in type(exc).__name__.lower() or "too many requests" in str(exc).lower():
        return RateLimited(None, f"yfinance: {exc}")
    return classify_http(exc, now=now)


class YFinancePrice:
    name = "yfinance"

    def __init__(
        self,
        fetch_fn: FetchFn | None = None,
        *,
        clock: Clock,
        calendar: MarketCalendar,
        history_fn: HistoryFn | None = None,
        recorder: Recorder | None = None,
        stale_after_s: float = 180.0,
        extended_stale_after_s: float = 1800.0,
    ) -> None:
        self.clock = clock
        self.calendar = calendar
        self.recorder = recorder
        self.stale_after_s = stale_after_s
        self.extended_stale_after_s = extended_stale_after_s
        self.capabilities: frozenset[Capability] = ALL_CAPS
        if fetch_fn is None or history_fn is None:
            defaults = _default_fns()
            if defaults is None:
                if fetch_fn is None:
                    log.warning("provider.disabled", provider=self.name, reason="extra 'yahoo'")
                    self.capabilities = frozenset()
                elif history_fn is None:
                    self.capabilities = ALL_CAPS - {Capability.BARS}
            else:
                fetch_fn = fetch_fn or defaults[0]
                history_fn = history_fn or defaults[1]
        self._fetch = fetch_fn
        self._history = history_fn

    @property
    def enabled(self) -> bool:
        return bool(self.capabilities)

    # ------------------------------------------------------------ quotes
    def parse_info(self, ticker: str, info: Mapping[str, Any]) -> PriceQuote | None:
        now = self.clock.now()
        session = self.calendar.session_at(now)
        regular = (_positive(info.get("regularMarketPrice")), info.get("regularMarketTime"))
        pick = regular
        if session is Session.PRE and _positive(info.get("preMarketPrice")):
            pick = (_positive(info.get("preMarketPrice")), info.get("preMarketTime"))
        elif session in (Session.POST, Session.CLOSED) and _positive(info.get("postMarketPrice")):
            pick = (_positive(info.get("postMarketPrice")), info.get("postMarketTime"))
        price, ts = pick
        if price is None:
            return None
        return PriceQuote(
            ticker=ticker,
            price=price,
            prev_close=_positive(info.get("regularMarketPreviousClose")),
            observed_at=_epoch(ts) or now,
            fetched_at=now,
            source=self.name,
            session=session,
            is_extended=is_extended(session),
        )

    async def get_quotes(self, tickers: Sequence[str]) -> list[PriceQuote]:
        if self._fetch is None:
            raise ProviderError("yfinance: extra 'yahoo' not installed", provider=self.name)
        wanted = list(tickers)
        try:
            raw = await asyncio.to_thread(self._fetch, wanted)
        except Exception as exc:
            self._record({"symbols": ",".join(wanted)}, None, error=type(exc).__name__)
            raise _map_error(exc, self.clock.now()) from exc
        self._record({"symbols": ",".join(wanted)}, raw)
        if not isinstance(raw, Mapping):
            raise BadData("yfinance: expected a mapping of info dicts", provider=self.name)
        quotes = []
        for ticker in wanted:
            info = raw.get(ticker)
            if isinstance(info, Mapping):
                q = self.parse_info(ticker, info)
                if q is not None:
                    quotes.append(q)
        return check_quotes(
            quotes,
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
        if self._history is None:
            raise ProviderError("yfinance: bars unavailable", provider=self.name)
        if res not in INTERVALS:
            raise ValueError(f"unsupported resolution {res!r}")
        try:
            rows = await asyncio.to_thread(self._history, ticker, start, end, res)
        except Exception as exc:
            raise _map_error(exc, self.clock.now()) from exc
        bars = []
        for row in rows:
            t = _epoch(row.get("t"))
            if t is None:
                raise BadData(f"yfinance: bar without time {row!r}", provider=self.name)
            try:
                bars.append(
                    PriceBar(
                        symbol=ticker,
                        res=BarRes(res),
                        t=t,
                        o=float(row["o"]),
                        h=float(row["h"]),
                        l=float(row["l"]),
                        c=float(row["c"]),
                        v=float(row.get("v") or 0),
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise BadData(f"yfinance: bad bar {row!r}: {exc}", provider=self.name) from exc
        return bars

    # ------------------------------------------------------------ recording
    def _record(self, params: dict[str, str], body: Any, *, error: str | None = None) -> None:
        if self.recorder is None:
            return
        self.recorder.record_exchange(
            method="CALL",
            url="yfinance://quote",
            params=params,
            status=None if error else 200,
            latency_ms=None,
            body=None if body is None else json.dumps(body, default=str, sort_keys=True),
            error=error,
        )

    async def aclose(self) -> None:
        return None
