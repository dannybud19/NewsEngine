"""GoogleNews outlet enricher (BUILD_PLAN P4) [O-34, O-42, O-46]."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.models import BreakerState
from newsengine.news.normalise import to_article
from newsengine.news.outlets import count_outlets, outlet_key
from newsengine.providers.base import Capability, OutletEnricher
from newsengine.providers.news.google_news import SEARCH_URL, GoogleNews
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import AllProvidersFailed, RateLimited
from newsengine.reliability.retry import RetryConfig
from tests.providers.news.conftest import fixture_bytes


@respx.mock
async def test_google_news_sources_become_outlets(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    route = respx.get(SEARCH_URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("google_news", "search_nvda.xml"))
    )
    gn = GoogleNews(client, clock=clock)
    assert isinstance(gn, OutletEnricher)
    since = clock.now() - timedelta(hours=1)
    items = await gn.outlets_for('"Nvidia" export ban', since)
    assert [outlet_key(i) for i in items] == ["reuters", "bloomberg", "timesofsandiego.com", None]
    assert items[0].headline == "US bars Nvidia from selling new AI chips to China"
    assert items[0].extra["source_url"] == "https://www.reuters.com"
    q = route.calls[0].request.url.params
    assert q["q"] == '"Nvidia" export ban when:1h'
    assert q["hl"] == "en-US" and q["gl"] == "US" and q["ceid"] == "US:en"
    # through the one counter: Yahoo Finance is an aggregator
    articles = [a for a in (to_article(i, clock) for i in items) if a is not None]
    count = count_outlets(articles, since)
    assert count.outlets == frozenset({"reuters", "bloomberg", "timesofsandiego.com"})
    assert count.tier1_total == 2


@respx.mock
async def test_google_news_429_backs_off_one_hour(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(429, text="<html>captcha</html>"))
    gn = GoogleNews(client, clock=clock)
    with pytest.raises(RateLimited) as exc:
        await gn.outlets_for("Nvidia", clock.now() - timedelta(hours=1))
    assert exc.value.retry_after == 3600
    chain = FailoverChain([gn], clock=clock, retry=RetryConfig(attempts=1), kind="enricher")
    with pytest.raises(AllProvidersFailed):
        await chain.call(
            lambda p: p.outlets_for("Nvidia", clock.now() - timedelta(hours=1)),
            Capability.OUTLETS,
        )
    breaker = chain.breakers["google_news"]
    assert breaker.state is BreakerState.OPEN
    assert breaker.open_for == pytest.approx(3600)
    clock.advance(3599)
    assert breaker.state is BreakerState.OPEN
    clock.advance(2)
    assert breaker.state is BreakerState.HALF_OPEN
