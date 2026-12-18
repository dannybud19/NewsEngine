"""Provider wiring: one Finnhub limit shared by quotes and news, hosts for the network gate
(P8a) [O-54, O-59, D-02]."""

from __future__ import annotations

from datetime import timedelta

from newsengine.clock import FakeClock
from newsengine.engine.factory import PROVIDER_HOSTS, build_providers
from newsengine.market.calendar import StaticCalendar
from tests.fakes.market import FakeMarket, engine_settings, et, make_engine

T0 = et(2026, 12, 16, 9, 40)


def test_finnhub_limiter_shared_and_counted_once() -> None:
    clock = FakeClock(T0)
    eng = make_engine(clock, FakeMarket(clock))
    finnhub = next(p for p in eng.providers.price if p.name == "finnhub")
    shared = eng.providers.limiters["finnhub"]
    assert finnhub.limiter is shared  # counted per HTTP call inside the adapter [O-59]
    assert "finnhub" not in eng.price_chain.limiters  # ... and never again by the chain
    news = next(p for p in eng.providers.media if p.name == "finnhub_news")
    assert news.limiter is shared  # one key, one limit, counted per HTTP call too [O-68]
    assert "finnhub_news" not in eng.news_chain.limiters
    eng.localdb.close()


def test_edgar_limiter_lives_in_the_adapter_not_the_poller() -> None:
    clock = FakeClock(T0)
    cfg = engine_settings(
        sec_user_agent="NewsEngine test-user test@example.com",
        providers={"news": {"primaries": ["edgar", "ir_rss"]}},
    )
    eng = make_engine(clock, FakeMarket(clock), cfg=cfg)
    edgar = next(p for p in eng.providers.primaries if p.name == "edgar")
    assert edgar.limiter is eng.providers.limiters["edgar"]  # per HTTP request [O-60(b)]
    assert "edgar" not in eng.news_poller.limiters  # ... and never again per poll
    eng.localdb.close()


class _CountingLimiter:
    def __init__(self) -> None:
        self.tokens = 0

    async def __aenter__(self) -> None:
        self.tokens += 1

    async def __aexit__(self, *exc: object) -> None:
        return None


async def test_finnhub_news_poll_consumes_one_token_per_http_call() -> None:
    """One news poll for 5 tickers plus the 2 market feeds is 7 HTTP calls = 7 tokens."""
    from newsengine.providers.http import make_client
    from newsengine.providers.news import FinnhubNews

    clock = FakeClock(T0)
    market = FakeMarket(clock)
    limiter = _CountingLimiter()
    news = FinnhubNews(
        make_client("finnhub_news", transport=market.transport),
        "-".join(["fake", "finnhub", "0001"]),
        clock=clock,
        limiter=limiter,
    )
    await news.get_news(["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"], T0 - timedelta(hours=1))
    http_calls = sum(n for k, n in market.calls.items() if k.startswith("finnhub.io"))
    assert http_calls == 7 and limiter.tokens == 7
    await news.aclose()


async def test_netgate_counts_finnhub_quotes_and_news_as_one_host() -> None:
    clock = FakeClock(T0)
    eng = make_engine(clock, FakeMarket(clock))
    assert PROVIDER_HOSTS["finnhub"] == PROVIDER_HOSTS["finnhub_news"]
    # both finnhub chains failing to connect is one host: a provider problem, not "offline"
    from newsengine.reliability.errors import TransientError

    err = TransientError("connect", is_connect=True)
    assert eng.netgate.observe_cycle([("finnhub", err), ("finnhub_news", err)]) is False
    assert eng.netgate.observe_cycle([("finnhub", err), ("alpaca", err)]) is True
    eng.localdb.close()


def test_missing_keys_disable_providers_never_crash() -> None:
    clock = FakeClock(T0)
    cal = StaticCalendar()
    extra = {"massive_api_key": "-".join(["fake", "massive", "0001"]), "sec_user_agent": "NE test"}
    full = engine_settings(
        **extra,
        providers={
            "news": {
                "primaries": ["edgar", "ir_rss", "nope"],
                "media_chain": ["finnhub_news", "massive_news", "yahoo_rss", "nope"],
                "enrichers": ["google_news"],
            }
        },
    )
    ps = build_providers(full, clock, cal, record=False)
    assert [p.name for p in ps.primaries] == ["edgar", "ir_rss"]
    assert [p.name for p in ps.media] == ["finnhub_news", "massive_news", "yahoo_rss"]
    assert ps.enricher is not None and ps.enricher.name == "google_news"
    bare = engine_settings(
        finnhub_api_key=None,
        alpaca_api_key_id=None,
        providers={"news": {"media_chain": ["finnhub_news", "massive_news"]}},
    )
    ps2 = build_providers(bare, clock, cal, record=False)
    assert ps2.price == [] and ps2.media == []
