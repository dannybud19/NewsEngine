"""Provider wiring: one Finnhub limit shared by quotes and news, hosts for the network gate
(P8a) [O-54, O-59, D-02]."""

from __future__ import annotations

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
    assert eng.news_chain.limiters["finnhub_news"] is shared  # one key, one limit
    eng.localdb.close()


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
