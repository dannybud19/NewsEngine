"""YahooRss adapter (BUILD_PLAN P4) [O-34]."""

from __future__ import annotations

from datetime import timedelta

import httpx
import respx

from newsengine.clock import FakeClock
from newsengine.news.outlets import outlet_id_for, outlet_key
from newsengine.providers.news.yahoo_rss import FEED_URL, YahooRss
from tests.providers.news.conftest import fixture_bytes


def _feed(req: httpx.Request) -> httpx.Response:
    name = "nvda.xml" if req.url.params["s"] == "NVDA" else "amzn.xml"
    return httpx.Response(200, content=fixture_bytes("yahoo_rss", name))


@respx.mock
async def test_outlet_derived_from_link(client: httpx.AsyncClient, clock: FakeClock) -> None:
    route = respx.get(FEED_URL).mock(side_effect=_feed)
    y = YahooRss(client, clock=clock)
    items = await y.get_news(["NVDA", "AMZN"], clock.now() - timedelta(hours=4))
    by_title = {i.headline: i for i in items}
    reuters = by_title["Nvidia beats revenue estimates as data center sales jump"]
    assert reuters.outlet_label is None  # Yahoo RSS has no publisher field
    assert outlet_key(reuters) == "reuters"
    original = by_title["Nvidia stock moves after hours"]
    assert outlet_key(original) is None  # Yahoo-hosted: aggregator, not an outlet
    assert outlet_id_for(original) == "yahoo"
    cnbc = by_title["Amazon agrees to buy robotics company"]
    assert outlet_key(cnbc) == "cnbc" and cnbc.tickers == ("AMZN",)
    assert reuters.tickers == ("NVDA",)
    params = route.calls[0].request.url.params
    assert params["s"] == "NVDA" and params["region"] == "US" and params["lang"] == "en-US"


@respx.mock
async def test_same_guid_under_two_tickers_merges_tags(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    respx.get(FEED_URL).mock(
        return_value=httpx.Response(200, content=fixture_bytes("yahoo_rss", "amzn.xml"))
    )
    items = await YahooRss(client, clock=clock).get_news(
        ["AMZN", "NVDA"], clock.now() - timedelta(hours=4)
    )
    assert len(items) == 1 and items[0].tickers == ("AMZN", "NVDA")
