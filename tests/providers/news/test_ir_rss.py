"""IrRss adapter (BUILD_PLAN P4) [O-34]."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.providers.news.ir_rss import IrRss
from newsengine.reliability.errors import BadData, TransientError
from newsengine.taxonomy import SourceKind
from tests.providers.news.conftest import fixture_bytes

NVDA_FEED = "https://nvidianews.nvidia.com/cats/press_release.xml"
AMZN_FEED = "https://press.aboutamazon.com/.rss"


@respx.mock
async def test_amazon_feed_parsed_as_company_source(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    respx.get(AMZN_FEED).mock(
        return_value=httpx.Response(200, content=fixture_bytes("ir_rss", "amzn.xml"))
    )
    ir = IrRss(client, {"AMZN": [AMZN_FEED]}, clock=clock)
    items = await ir.get_news(["AMZN"], clock.now() - timedelta(days=2))
    assert [i.headline for i in items] == [
        "Amazon Announces Agreement to Acquire Robotics Company",
        "AWS Announces New Region",
    ]
    deal = items[0]
    assert deal.source_kind is SourceKind.COMPANY
    assert deal.tickers == ("AMZN",)
    assert deal.provider == "ir_rss"
    assert deal.published_at.isoformat() == "2026-12-17T19:00:00+00:00"
    assert deal.url.startswith("https://press.aboutamazon.com/2026/12/")
    assert deal.snippet is not None and "acquire a robotics company" in deal.snippet


@respx.mock
async def test_nvda_feed_html_description_and_since(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    respx.get(NVDA_FEED).mock(
        return_value=httpx.Response(200, content=fixture_bytes("ir_rss", "nvda.xml"))
    )
    ir = IrRss(client, {"NVDA": [NVDA_FEED]}, clock=clock)
    items = await ir.get_news(["NVDA"], clock.now() - timedelta(hours=1))
    assert len(items) == 1  # the 30 Nov item is older than `since`
    assert items[0].snippet == "Record quarterly revenue of $68.1 billion, up 12% from Q3."
    # a ticker with no configured feed returns nothing and calls nothing
    assert await ir.get_news(["GOOGL"], clock.now() - timedelta(days=30)) == []


@respx.mock
async def test_one_failing_feed_does_not_sink_the_others(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    respx.get(NVDA_FEED).mock(return_value=httpx.Response(503))
    respx.get(AMZN_FEED).mock(
        return_value=httpx.Response(200, content=fixture_bytes("ir_rss", "amzn.xml"))
    )
    ir = IrRss(client, {"NVDA": [NVDA_FEED], "AMZN": [AMZN_FEED]}, clock=clock)
    items = await ir.get_news(["NVDA", "AMZN"], clock.now() - timedelta(days=2))
    assert {i.tickers for i in items} == {("AMZN",)}
    # every feed failing is a failed poll
    with pytest.raises(TransientError):
        await ir.get_news(["NVDA"], clock.now() - timedelta(days=2))


@respx.mock
async def test_non_feed_body_is_bad_data(client: httpx.AsyncClient, clock: FakeClock) -> None:
    respx.get(NVDA_FEED).mock(return_value=httpx.Response(200, text="<html>maintenance</html>"))
    ir = IrRss(client, {"NVDA": [NVDA_FEED]}, clock=clock)
    with pytest.raises(BadData):
        await ir.get_news(["NVDA"], clock.now() - timedelta(days=2))


def test_no_feeds_no_capabilities(client: httpx.AsyncClient, clock: FakeClock) -> None:
    assert IrRss(client, {"GOOGL": []}, clock=clock).capabilities == frozenset()
