"""MassiveNews adapter (BUILD_PLAN P4) [O-34]."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.news.outlets import outlet_key
from newsengine.providers.news.massive import MassiveNews
from newsengine.reliability.errors import AuthError, BadData
from tests.providers.news.conftest import fixture_bytes

KEY = "massive-test-key-not-real"
URL = "https://api.massive.com/v2/reference/news"


@respx.mock
async def test_multi_ticker_tags_and_publisher(client: httpx.AsyncClient, clock: FakeClock) -> None:
    route = respx.get(URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("massive_news", "news_nvda.json"))
    )
    m = MassiveNews(client, KEY, clock=clock)
    since = clock.now() - timedelta(hours=8)
    items = await m.get_news(["NVDA"], since)
    fool, inv = items
    assert fool.tickers == ("NVDA", "MSFT", "AMZN", "AVGO")
    assert fool.outlet_label == "The Motley Fool"
    assert fool.extra["source_url"] == "https://www.fool.com/"
    assert fool.provider_id == "a1b2c3"
    assert fool.published_at.isoformat() == "2026-12-17T20:05:00+00:00"
    assert fool.snippet == "Nvidia, Microsoft and Amazon look cheap."
    assert outlet_key(fool) == "fool"
    assert inv.outlet_label == "Investing.com" and outlet_key(inv) == "investing"
    req = route.calls[0].request
    assert req.url.params["ticker"] == "NVDA"
    assert req.url.params["published_utc.gte"] == since.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert req.headers["Authorization"] == f"Bearer {KEY}"
    assert KEY not in str(req.url)


@respx.mock
async def test_errors(client: httpx.AsyncClient, clock: FakeClock) -> None:
    m = MassiveNews(client, KEY, clock=clock)
    since = clock.now() - timedelta(hours=1)
    respx.get(URL).mock(return_value=httpx.Response(401))
    with pytest.raises(AuthError):
        await m.get_news(["NVDA"], since)
    respx.get(URL).mock(return_value=httpx.Response(200, json={"status": "ERROR"}))
    with pytest.raises(BadData):
        await m.get_news(["NVDA"], since)


def test_no_key_no_capabilities(client: httpx.AsyncClient, clock: FakeClock) -> None:
    assert MassiveNews(client, None, clock=clock).capabilities == frozenset()
