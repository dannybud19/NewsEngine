"""Build the provider adapters, limiters and failover chains from settings (ARCH 6, 7) [O-20,
O-26, O-34, O-46, O-54, O-59].

- Price providers come from ``providers.price.make_price_providers`` in config order; a
  provider without its key is left out (D-02).
- News: primaries (EDGAR, company IR RSS) are always polled directly; the media chain
  (Finnhub news, Massive, Yahoo RSS) is fanned in; Google News RSS is the on-demand enricher.
- One Finnhub key, one limit: the same :class:`ProviderLimiter` object goes into the Finnhub
  price adapter and into the ``finnhub_news`` adapter, each counting per HTTP call
  (one ``/company-news`` per ticker plus the market feeds). Neither chain gets that limiter,
  so nothing is counted twice [O-59, O-68].
- :data:`PROVIDER_HOSTS` feeds ``NetworkGate(hosts=...)``: Finnhub quotes and Finnhub news
  share ``finnhub.io`` and count as one host when the gate decides "offline" [O-54].
"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.config import ProviderLimit, Settings
from newsengine.localdb import LocalDB
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.models import NewsItem
from newsengine.providers.base import NewsProvider, OutletEnricher, PriceProvider
from newsengine.providers.http import make_client
from newsengine.providers.news import (
    EdgarFilings,
    FinnhubNews,
    GoogleNews,
    IrRss,
    MassiveNews,
    YahooRss,
)
from newsengine.providers.price import make_price_providers
from newsengine.recording.recorder import Recorder
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.limiter import ProviderLimiter, QuotaCounter
from newsengine.reliability.netgate import NetworkGate

log = get_logger(__name__)

PROVIDER_HOSTS: dict[str, str] = {
    "finnhub": "finnhub.io",
    "finnhub_news": "finnhub.io",
    "alpaca": "data.alpaca.markets",
    "yfinance": "query1.finance.yahoo.com",
    "yahoo_rss": "feeds.finance.yahoo.com",
    "edgar": "sec.gov",
    "ir_rss": "company-newsrooms",
    "massive_news": "api.massive.com",
    "google_news": "news.google.com",
}


@dataclass
class ProviderSet:
    """Every adapter the engine talks to. Tests and replays build one by hand."""

    price: list[PriceProvider] = field(default_factory=list)
    primaries: list[NewsProvider] = field(default_factory=list)
    media: list[NewsProvider] = field(default_factory=list)
    enricher: OutletEnricher | None = None
    limiters: dict[str, ProviderLimiter] = field(default_factory=dict)

    def all(self) -> list[Any]:
        out: list[Any] = [*self.price, *self.primaries, *self.media]
        if self.enricher is not None:
            out.append(self.enricher)
        return out

    async def aclose(self) -> None:
        for p in self.all():
            close = getattr(p, "aclose", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await close()


def _secret(settings: Settings, name: str) -> str | None:
    value = getattr(settings, name)
    return value.get_secret_value() if value is not None else None


def make_limiters(settings: Settings, clock: Clock) -> dict[str, ProviderLimiter]:
    """One limiter per configured ``per_minute``; ``finnhub_news`` shares Finnhub's [O-59]."""
    limits: dict[str, ProviderLimit] = {
        **settings.providers.price.limits,
        **settings.providers.news.limits,
    }
    out = {
        name: ProviderLimiter.per_minute(lim.per_minute, clock)
        for name, lim in limits.items()
        if lim.per_minute
    }
    if "finnhub" in out:
        out["finnhub_news"] = out["finnhub"]  # one key, one limit
    return out


def make_quotas(
    settings: Settings, localdb: LocalDB, clock: Clock, names: Sequence[str]
) -> dict[str, QuotaCounter]:
    """Daily counters for every provider (unlimited unless ``per_day`` is configured), kept
    in LocalDB so a restart does not reset them; they also feed ``/health``."""
    limits = {**settings.providers.price.limits, **settings.providers.news.limits}
    out = {}
    for name in names:
        lim = limits.get(name)
        out[name] = QuotaCounter(localdb, name, lim.per_day if lim else None, clock=clock)
    return out


def build_providers(
    settings: Settings,
    clock: Clock,
    calendar: MarketCalendar,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    record: bool | None = None,
) -> ProviderSet:
    """Adapters for the configured chains. ``transport`` replaces the network (a respx mock,
    a ``ReplayTransport`` or a fake market); ``record`` defaults to ``app.record`` and writes
    raw responses to ``app.recordings_dir`` (D-14)."""
    limiters = make_limiters(settings, clock)
    do_record = settings.app.record if record is None else record

    def recorder_for(name: str) -> Recorder | None:
        return Recorder.from_settings(settings, clock, name) if do_record else None

    def client(name: str, **kw: Any) -> httpx.AsyncClient:
        return make_client(name, settings, recorder_for(name), transport, **kw)

    price = make_price_providers(
        settings,
        clock,
        calendar,
        recorder_for=recorder_for,
        transport=transport,
        limiters=limiters,
    )
    news_cfg = settings.providers.news
    primaries: list[NewsProvider] = []
    for name in news_cfg.primaries:
        if name == "edgar":
            ua = _secret(settings, "sec_user_agent")
            ciks = {t.symbol: t.cik for t in settings.tickers if t.cik}
            # the adapter sends the declared User-Agent per request; the recorder scrubs it
            primaries.append(
                EdgarFilings(client(name), ua, ciks, clock=clock, limiter=limiters.get(name))
            )
        elif name == "ir_rss":
            feeds = {t.symbol: list(t.ir_feeds) for t in settings.tickers if t.ir_feeds}
            primaries.append(IrRss(client(name), feeds, clock=clock))
        else:
            log.warning("provider.unknown", provider=name, kind="news_primary")
    media: list[NewsProvider] = []
    for name in news_cfg.media_chain:
        if name == "finnhub_news":
            key = _secret(settings, "finnhub_api_key")
            if not key:
                log.warning("provider.disabled", provider=name, reason="FINNHUB_API_KEY unset")
                continue
            media.append(
                FinnhubNews(client(name), key, clock=clock, limiter=limiters.get("finnhub"))
            )
        elif name == "massive_news":
            key = _secret(settings, "massive_api_key")
            if not key:
                log.warning("provider.disabled", provider=name, reason="MASSIVE_API_KEY unset")
                continue
            media.append(MassiveNews(client(name), key, clock=clock))
        elif name == "yahoo_rss":
            media.append(YahooRss(client(name), clock=clock))
        else:
            log.warning("provider.unknown", provider=name, kind="news_media")
    enricher: OutletEnricher | None = None
    if "google_news" in news_cfg.enrichers:
        enricher = GoogleNews(client("google_news"), clock=clock)
    return ProviderSet(
        price=list(price),
        primaries=primaries,
        media=media,
        enricher=enricher,
        limiters=limiters,
    )


def build_chains(
    providers: ProviderSet,
    settings: Settings,
    clock: Clock,
    netgate: NetworkGate,
    quotas: dict[str, QuotaCounter],
) -> tuple[FailoverChain[Any], FailoverChain[Any]]:
    """(price chain, media news chain). The Finnhub limiter lives inside the Finnhub price
    adapter, so the price chain gets every limiter except ``finnhub`` [O-59]."""
    price_limiters = {
        p.name: providers.limiters[p.name]
        for p in providers.price
        if p.name in providers.limiters and p.name != "finnhub"
    }
    # finnhub_news acquires the shared Finnhub limiter per HTTP call inside the adapter
    news_limiters = {
        p.name: providers.limiters[p.name]
        for p in providers.media
        if p.name in providers.limiters and p.name != "finnhub_news"
    }
    price_chain: FailoverChain[Any] = FailoverChain(
        providers.price,
        clock=clock,
        limiters=price_limiters,
        quotas={p.name: quotas[p.name] for p in providers.price if p.name in quotas},
        netgate=netgate,
        sticky_s=float(settings.providers.price.sticky_s),
        kind="price",
    )
    news_chain: FailoverChain[Any] = FailoverChain(
        providers.media,
        clock=clock,
        limiters=news_limiters,
        quotas={p.name: quotas[p.name] for p in providers.media if p.name in quotas},
        netgate=netgate,
        kind="news",
    )
    return price_chain, news_chain


class LimitedEnricher:
    """The on-demand enricher behind its limiter and the network gate: while the gate is
    offline no lookup is attempted (the enrichment trigger retries nothing; its re-check
    covers it) [O-43]."""

    def __init__(
        self,
        inner: OutletEnricher,
        limiter: ProviderLimiter | None,
        netgate: NetworkGate | None,
    ) -> None:
        self.inner = inner
        self.name = inner.name
        self.limiter = limiter
        self.netgate = netgate

    async def outlets_for(self, query: str, since: datetime) -> list[NewsItem]:
        if self.netgate is not None and self.netgate.offline:
            return []
        try:
            if self.limiter is not None:
                async with self.limiter:
                    return await self.inner.outlets_for(query, since)
            return await self.inner.outlets_for(query, since)
        except Exception as exc:  # enrichment never breaks a decision (ARCH 10.4)
            log.warning("enrich.lookup_failed", error=type(exc).__name__, detail=str(exc)[:200])
            return []

    async def aclose(self) -> None:
        close = getattr(self.inner, "aclose", None)
        if close is not None:
            await close()
