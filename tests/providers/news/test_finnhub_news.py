"""FinnhubNews adapter (BUILD_PLAN P4) [O-34]."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.news.normalise import SNIPPET_MAX
from newsengine.providers.base import Capability, NewsProvider
from newsengine.providers.news.finnhub import FinnhubNews
from newsengine.reliability.errors import BadData, RateLimited, TransientError
from tests.providers.news.conftest import fixture_bytes

KEY = "fh-test-key-not-real"
COMPANY = "https://finnhub.io/api/v1/company-news"
MARKET = "https://finnhub.io/api/v1/news"


def _json(name: str) -> httpx.Response:
    return httpx.Response(200, content=fixture_bytes("finnhub_news", name))


@respx.mock
async def test_parses_company_news_and_dedupes_by_id(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    fh = FinnhubNews(client, KEY, clock=clock, market_categories=())
    assert isinstance(fh, NewsProvider)
    route = respx.get(COMPANY).mock(
        side_effect=[_json("company_news_nvda.json"), _json("company_news_nvda_repeat.json")]
    )
    since = clock.now() - timedelta(hours=3)
    first = await fh.get_news(["NVDA"], since)
    assert [i.provider_id for i in first] == ["131000001", "131000002", "131000003"]
    beat = first[0]
    assert beat.provider == "finnhub_news"
    assert beat.outlet_label == "Reuters"
    assert beat.tickers == ("NVDA",)
    assert beat.published_at.isoformat() == "2026-12-17T20:20:00+00:00"
    assert beat.snippet is not None and len(beat.snippet) <= SNIPPET_MAX  # summary trimmed
    # second poll returns the same id again: nothing new
    second = await fh.get_news(["NVDA"], since)
    assert second == []
    req = route.calls[0].request
    assert req.url.params["symbol"] == "NVDA"
    assert req.url.params["from"] == "2026-12-17" and req.url.params["to"] == "2026-12-17"
    # the key travels as a header, never in the URL
    assert req.headers["X-Finnhub-Token"] == KEY
    assert KEY not in str(req.url)


@respx.mock
async def test_same_id_under_two_tickers_is_one_item(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    fh = FinnhubNews(client, KEY, clock=clock, market_categories=())
    respx.get(COMPANY).mock(return_value=_json("company_news_nvda_repeat.json"))
    items = await fh.get_news(["NVDA", "MSFT"], clock.now() - timedelta(hours=2))
    assert len(items) == 1 and items[0].tickers == ("MSFT", "NVDA")


@respx.mock
async def test_market_news_uses_min_id(client: httpx.AsyncClient, clock: FakeClock) -> None:
    fh = FinnhubNews(client, KEY, clock=clock)
    route = respx.get(MARKET).mock(
        side_effect=[_json("market_news_merger.json"), _json("market_news_merger_next.json")]
    )
    first = await fh.market_news("merger")
    assert {i.provider_id for i in first} == {"7000", "7001"}
    assert all(i.tickers == () for i in first)
    assert "minId" not in route.calls[0].request.url.params
    second = await fh.market_news("merger")
    assert route.calls[1].request.url.params["minId"] == "7001"
    assert [i.provider_id for i in second] == ["7002"]


@respx.mock
async def test_get_news_includes_merger_feed(client: httpx.AsyncClient, clock: FakeClock) -> None:
    fh = FinnhubNews(client, KEY, clock=clock)
    respx.get(COMPANY).mock(return_value=httpx.Response(200, json=[]))
    respx.get(MARKET).mock(return_value=_json("market_news_merger.json"))
    items = await fh.get_news(["MSFT"], clock.now() - timedelta(hours=2))
    assert {i.outlet_label for i in items} == {"Bloomberg", "CNBC"}


@respx.mock
async def test_errors_map_to_reliability_errors(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    fh = FinnhubNews(client, KEY, clock=clock, market_categories=())
    since = clock.now() - timedelta(hours=1)
    respx.get(COMPANY).mock(return_value=httpx.Response(429, headers={"Retry-After": "30"}))
    with pytest.raises(RateLimited) as exc:
        await fh.get_news(["NVDA"], since)
    assert exc.value.retry_after == 30
    respx.get(COMPANY).mock(return_value=httpx.Response(500))
    with pytest.raises(TransientError):
        await fh.get_news(["NVDA"], since)
    respx.get(COMPANY).mock(return_value=httpx.Response(200, content=b"{not json"))
    with pytest.raises(BadData):
        await fh.get_news(["NVDA"], since)
    respx.get(COMPANY).mock(return_value=httpx.Response(200, json={"error": "x"}))
    with pytest.raises(BadData):
        await fh.get_news(["NVDA"], since)
    respx.get(COMPANY).mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(TransientError) as conn:
        await fh.get_news(["NVDA"], since)
    assert conn.value.is_connect


def test_no_key_means_no_capabilities(client: httpx.AsyncClient, clock: FakeClock) -> None:
    assert FinnhubNews(client, None, clock=clock).capabilities == frozenset()
    assert Capability.NEWS in FinnhubNews(client, KEY, clock=clock).capabilities


@respx.mock
async def test_items_outside_window_dropped(client: httpx.AsyncClient, clock: FakeClock) -> None:
    fh = FinnhubNews(client, KEY, clock=clock, market_categories=())
    rows = json.loads(fixture_bytes("finnhub_news", "company_news_nvda.json"))
    respx.get(COMPANY).mock(return_value=httpx.Response(200, json=rows))
    # 20:05 UTC: the 19:20 preview is older and dropped
    items = await fh.get_news(["NVDA"], clock.now() - timedelta(minutes=85))
    assert [i.provider_id for i in items] == ["131000001", "131000002"]


@respx.mock
async def test_market_feed_failure_never_loses_company_items(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    fh = FinnhubNews(client, KEY, clock=clock)
    respx.get(COMPANY).mock(return_value=_json("company_news_nvda_repeat.json"))
    market = respx.get(MARKET).mock(return_value=httpx.Response(429))
    since = clock.now() - timedelta(hours=3)
    first = await fh.get_news(["NVDA"], since)
    assert [i.provider_id for i in first] == ["131000001"]  # company items survive the 429
    # the market cursor did not move, so the feed is retried next poll and delivers
    market.mock(return_value=_json("market_news_merger.json"))
    second = await fh.get_news(["NVDA"], since)
    assert {i.provider_id for i in second} == {"7000", "7001"}
    assert "minId" not in market.calls[-1].request.url.params


@respx.mock
async def test_failed_poll_is_repeated_in_full(client: httpx.AsyncClient, clock: FakeClock) -> None:
    fh = FinnhubNews(client, KEY, clock=clock, market_categories=())

    def company(req: httpx.Request) -> httpx.Response:
        if req.url.params["symbol"] == "MSFT":
            return httpx.Response(503)
        return _json("company_news_nvda_repeat.json")

    route = respx.get(COMPANY).mock(side_effect=company)
    since = clock.now() - timedelta(hours=3)
    with pytest.raises(TransientError):
        await fh.get_news(["NVDA", "MSFT"], since)
    route.mock(side_effect=None, return_value=_json("company_news_nvda_repeat.json"))
    again = await fh.get_news(["NVDA", "MSFT"], since)
    assert [i.provider_id for i in again] == ["131000001"]  # not lost to the failed poll


@respx.mock
async def test_market_general_and_merger_every_five_minutes(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    fh = FinnhubNews(client, KEY, clock=clock)
    assert fh.market_categories == ("general", "merger")
    respx.get(COMPANY).mock(return_value=httpx.Response(200, json=[]))
    market = respx.get(MARKET).mock(return_value=httpx.Response(200, json=[]))
    since = clock.now() - timedelta(hours=1)
    await fh.get_news(["NVDA"], since)
    assert [c.request.url.params["category"] for c in market.calls] == ["general", "merger"]
    clock.advance(120)  # company news every 2 min, market not yet due
    await fh.get_news(["NVDA"], since)
    assert market.call_count == 2
    clock.advance(200)
    await fh.get_news(["NVDA"], since)
    assert market.call_count == 4


@respx.mock
async def test_future_items_passed_on_when_open_ended(
    client: httpx.AsyncClient, clock: FakeClock
) -> None:
    rows = json.loads(fixture_bytes("finnhub_news", "company_news_nvda_repeat.json"))
    rows[0]["datetime"] = int((clock.now() + timedelta(hours=5)).timestamp())
    respx.get(COMPANY).mock(return_value=httpx.Response(200, json=rows))
    fh = FinnhubNews(client, KEY, clock=clock, market_categories=())
    items = await fh.get_news(["NVDA"], clock.now() - timedelta(hours=1))
    assert len(items) == 1  # left for to_article to log and reject [O-32]
