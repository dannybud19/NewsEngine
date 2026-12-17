"""Price adapters: Finnhub (primary), Alpaca IEX (secondary), yfinance (extended filler).
Twelve Data was cut by O-46; D-05 is still met with three sources.

:func:`make_price_providers` builds the configured chain order from settings. A provider whose
key is missing (or, for yfinance, whose extra is missing) is left out with a log line, never a
crash (D-02).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

import httpx

from newsengine.clock import Clock
from newsengine.config import Settings
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.providers.base import PriceProvider
from newsengine.providers.http import make_client
from newsengine.providers.price.alpaca import AlpacaPrice
from newsengine.providers.price.common import check_quotes
from newsengine.providers.price.finnhub import FinnhubPrice
from newsengine.providers.price.yfinance import FetchFn, HistoryFn, YFinancePrice
from newsengine.recording.recorder import Recorder
from newsengine.reliability.limiter import ProviderLimiter

log = get_logger(__name__)

__all__ = [
    "AlpacaPrice",
    "FinnhubPrice",
    "YFinancePrice",
    "check_quotes",
    "make_price_providers",
]


def _secret(settings: Settings, name: str) -> str | None:
    value = getattr(settings, name)
    return value.get_secret_value() if value is not None else None


def make_price_providers(
    settings: Settings,
    clock: Clock,
    calendar: MarketCalendar,
    *,
    recorder_for: Callable[[str], Recorder | None] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    yf_fetch: FetchFn | None = None,
    yf_history: HistoryFn | None = None,
    limiters: Mapping[str, ProviderLimiter] | None = None,
) -> list[PriceProvider]:
    """Providers in ``settings.providers.price.chain`` order, skipping unusable ones.

    ``limiters["finnhub"]`` goes into the Finnhub adapter (counted per HTTP call and shared
    with Finnhub news); keep it out of the price chain's ``limiters``."""
    cfg = settings.providers.price
    stale_s, ext_s = float(cfg.stale_after_s), float(cfg.extended_stale_after_s)
    rec = recorder_for or (lambda _name: None)
    if not settings.app.record:  # D-14 switch: no recording at all
        rec = lambda _name: None  # noqa: E731
    out: list[PriceProvider] = []
    for name in cfg.chain:
        if name == "finnhub":
            key = _secret(settings, "finnhub_api_key")
            if not key:
                log.warning("provider.disabled", provider=name, reason="FINNHUB_API_KEY unset")
                continue
            client = make_client(name, settings, rec(name), transport)
            out.append(
                FinnhubPrice(
                    client,
                    key,
                    clock=clock,
                    calendar=calendar,
                    stale_after_s=stale_s,
                    extended_stale_after_s=ext_s,
                    limiter=(limiters or {}).get("finnhub"),
                )
            )
        elif name == "alpaca":
            key_id = _secret(settings, "alpaca_api_key_id")
            secret = _secret(settings, "alpaca_api_secret_key")
            if not key_id or not secret:
                log.warning("provider.disabled", provider=name, reason="ALPACA keys unset")
                continue
            client = make_client(name, settings, rec(name), transport)
            out.append(
                AlpacaPrice(
                    client,
                    key_id,
                    secret,
                    clock=clock,
                    calendar=calendar,
                    stale_after_s=stale_s,
                    extended_stale_after_s=ext_s,
                )
            )
        elif name == "yfinance":
            yf = YFinancePrice(
                yf_fetch,
                clock=clock,
                calendar=calendar,
                history_fn=yf_history,
                recorder=rec(name),
                min_interval_s=float(cfg.yfinance_interval_s),
                stale_after_s=stale_s,
                extended_stale_after_s=ext_s,
            )
            if yf.enabled:
                out.append(yf)
        else:
            log.warning("provider.unknown", provider=name, kind="price")
    return out
