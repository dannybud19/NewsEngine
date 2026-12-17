"""NewsPoller (BUILD_PLAN P4) [O-26, O-34, D-05, D-07]."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import respx

from newsengine.clock import FakeClock
from newsengine.config import DEFAULT_TICKERS
from newsengine.models import NewsItem
from newsengine.news.poller import NewsPoller, state_key
from newsengine.news.relevance import RelevanceGate
from newsengine.providers.news import EdgarFilings, FinnhubNews, IrRss, MassiveNews, YahooRss
from newsengine.providers.news.edgar import GETCURRENT_URL
from newsengine.providers.news.yahoo_rss import FEED_URL as YAHOO_URL
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.retry import RetryConfig
from newsengine.store.memory import InMemoryStore
from tests.providers.news.conftest import NOW, fixture_bytes

UA = "NewsEngine test-user test@example.com"
KEY = "test-key-not-real"
CIKS = {t.symbol: t.cik for t in DEFAULT_TICKERS if t.cik}
NVDA_FEED = "https://nvidianews.nvidia.com/cats/press_release.xml"
AMZN_FEED = "https://press.aboutamazon.com/.rss"
FINNHUB = "https://finnhub.io/api/v1/company-news"
MASSIVE = "https://api.massive.com/v2/reference/news"
EMPTY_RSS = b'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title></channel></rss>'


def _ok(provider: str, name: str) -> httpx.Response:
    return httpx.Response(200, content=fixture_bytes(provider, name))


class Routes:
    def __init__(self) -> None:
        self.edgar = respx.get(GETCURRENT_URL).mock(
            side_effect=lambda r: _ok(
                "edgar",
                "getcurrent_8k.atom" if r.url.params["type"] == "8-K" else "getcurrent_4.atom",
            )
        )
        self.submissions = respx.get(url__startswith="https://data.sec.gov/submissions/").mock(
            return_value=_ok("edgar", "submissions_nvda.json")
        )
        self.ir_nvda = respx.get(NVDA_FEED).mock(return_value=_ok("ir_rss", "nvda.xml"))
        self.ir_amzn = respx.get(AMZN_FEED).mock(return_value=_ok("ir_rss", "amzn.xml"))
        self.finnhub = respx.get(FINNHUB).mock(side_effect=self._finnhub)
        self.massive = respx.get(MASSIVE).mock(side_effect=self._massive)
        self.yahoo = respx.get(YAHOO_URL).mock(side_effect=self._yahoo)

    @staticmethod
    def _finnhub(r: httpx.Request) -> httpx.Response:
        if r.url.params["symbol"] == "NVDA":
            return _ok("finnhub_news", "company_news_nvda.json")
        return httpx.Response(200, json=[])

    @staticmethod
    def _massive(r: httpx.Request) -> httpx.Response:
        if r.url.params["ticker"] == "NVDA":
            return _ok("massive_news", "news_nvda.json")
        return httpx.Response(200, json={"results": [], "status": "OK"})

    @staticmethod
    def _yahoo(r: httpx.Request) -> httpx.Response:
        s = r.url.params["s"]
        if s in ("NVDA", "AMZN"):
            return _ok("yahoo_rss", f"{s.lower()}.xml")
        return httpx.Response(200, content=EMPTY_RSS)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
def store() -> InMemoryStore:
    return InMemoryStore()


@pytest.fixture
async def poller(clock: FakeClock, store: InMemoryStore) -> NewsPoller:
    client = httpx.AsyncClient()
    edgar = EdgarFilings(client, UA, CIKS, clock=clock)
    ir = IrRss(client, {"NVDA": [NVDA_FEED], "AMZN": [AMZN_FEED]}, clock=clock)
    media = FailoverChain(
        [
            FinnhubNews(client, KEY, clock=clock, market_categories=()),
            MassiveNews(client, KEY, clock=clock),
            YahooRss(client, clock=clock),
        ],
        clock=clock,
        retry=RetryConfig(attempts=1),
        kind="news",
    )
    return NewsPoller([edgar, ir], media, store, RelevanceGate(DEFAULT_TICKERS), clock)


@respx.mock
async def test_primaries_always_polled(poller: NewsPoller, clock: FakeClock) -> None:
    routes = Routes()
    new = await poller.tick()
    assert routes.edgar.call_count == 2  # 8-K and Form 4 feeds
    assert routes.ir_nvda.called and routes.ir_amzn.called
    # media chain healthy: only the top two are asked
    assert routes.finnhub.called and routes.massive.called and not routes.yahoo.called
    assert any(a.outlet_id == "sec" for a in new)
    assert any(a.source_kind == "company" for a in new)
    edgar_before, ir_before = routes.edgar.call_count, routes.ir_nvda.call_count
    finnhub_before = routes.finnhub.call_count
    clock.advance(4 * 60)  # edgar (60 s), IR (180 s) and finnhub (120 s) are due again
    await poller.tick()
    assert routes.edgar.call_count > edgar_before
    assert routes.ir_nvda.call_count > ir_before
    assert routes.finnhub.call_count > finnhub_before
    assert routes.massive.call_count == 5  # not due again (15 min cadence)
    assert not routes.yahoo.called


@respx.mock
async def test_fan_in_top_two(poller: NewsPoller, clock: FakeClock, store: InMemoryStore) -> None:
    routes = Routes()
    routes.finnhub.mock(side_effect=None, return_value=httpx.Response(500))
    new = await poller.tick()
    assert routes.finnhub.called
    assert routes.massive.called and routes.yahoo.called  # both fill in this cycle [O-26]
    providers = {pid.split(":")[0] for a in new for pid in a.provider_ids}
    assert {"massive_news", "yahoo_rss"} <= providers
    st = await store.get_ingest_state(state_key("finnhub_news"))
    assert st is not None and st.consecutive_failures == 1 and st.watermark is None


@respx.mock
async def test_exact_duplicates_across_providers_stored_once(
    poller: NewsPoller, store: InMemoryStore
) -> None:
    routes = Routes()
    routes.massive.mock(side_effect=None, return_value=httpx.Response(500))
    new = await poller.tick()
    beats = [a for a in new if a.canonical_url.startswith("https://reuters.com/technology/")]
    assert len(beats) == 1
    stored = await store.find_exact(None, beats[0].id, beats[0].title_key)
    assert stored is not None
    assert stored.provider_ids == ["finnhub_news:131000001", "yahoo_rss:reuters-nvda-beat"]
    assert stored.outlet_id == "reuters"
    recent = await store.recent_articles("NVDA", NOW - timedelta(days=1))
    assert len([a for a in recent if a.id == beats[0].id]) == 1


@respx.mock
async def test_watermark_advances_only_on_success(
    poller: NewsPoller, clock: FakeClock, store: InMemoryStore
) -> None:
    routes = Routes()
    await poller.tick()
    first = await store.get_ingest_state(state_key("finnhub_news"))
    assert first is not None and first.watermark == NOW and first.consecutive_failures == 0
    routes.finnhub.mock(side_effect=None, return_value=httpx.Response(503))
    clock.advance(3 * 60)
    await poller.tick()
    failed = await store.get_ingest_state(state_key("finnhub_news"))
    assert failed is not None
    assert failed.watermark == NOW  # unchanged
    assert failed.last_success == NOW
    assert failed.consecutive_failures == 1 and failed.last_error is not None
    routes.finnhub.mock(side_effect=Routes._finnhub)
    clock.advance(30 * 60)
    later = clock.now()
    await poller.tick()
    ok = await store.get_ingest_state(state_key("finnhub_news"))
    assert ok is not None and ok.watermark == later and ok.consecutive_failures == 0
    # a failing primary keeps its old watermark too
    edgar = await store.get_ingest_state(state_key("edgar"))
    assert edgar is not None and edgar.watermark == later


@respx.mock
async def test_primary_failure_does_not_stop_the_tick(
    poller: NewsPoller, store: InMemoryStore
) -> None:
    routes = Routes()
    routes.edgar.mock(side_effect=None, return_value=httpx.Response(503))
    new = await poller.tick()
    assert new  # IR and media still delivered
    st = await store.get_ingest_state(state_key("edgar"))
    assert st is not None and st.consecutive_failures == 1 and st.watermark is None


@respx.mock
async def test_disabled_edgar_is_skipped(clock: FakeClock, store: InMemoryStore) -> None:
    routes = Routes()
    client = httpx.AsyncClient()
    media = FailoverChain([YahooRss(client, clock=clock)], clock=clock, retry=RetryConfig(1))
    p = NewsPoller(
        [EdgarFilings(client, None, CIKS, clock=clock)],
        media,
        store,
        RelevanceGate(DEFAULT_TICKERS),
        clock,
    )
    await p.tick()
    assert not routes.edgar.called and routes.yahoo.called
    assert await store.get_ingest_state(state_key("edgar")) is None


async def test_ingest_routes_roundups_and_drops_irrelevant(
    poller: NewsPoller, store: InMemoryStore
) -> None:
    def item(headline: str, url: str, tickers: tuple[str, ...]) -> NewsItem:
        return NewsItem(
            provider="massive_news",
            provider_id=url[-3:],
            url=url,
            headline=headline,
            published_at=NOW,
            first_seen_at=NOW,
            tickers=tickers,
        )

    roundup = item(
        "3 AI Stocks to Buy Before 2027", "https://fool.com/r01", ("NVDA", "MSFT", "AMZN")
    )
    fruit = item("Apple harvest hits record", "https://farm.example/a02", ())
    good = item("Nvidia wins export licence", "https://investing.com/n03", ("NVDA",))
    new = await poller.ingest([roundup, fruit, good])
    assert [a.title for a in new] == ["Nvidia wins export licence"]
    assert new[0].tickers == ["NVDA"] and new[0].relevance == {"NVDA": 90.0}
    stored = await store.recent_articles("NVDA", NOW - timedelta(hours=1))
    flagged = [a for a in stored if "roundup" in a.flags]
    assert len(flagged) == 1 and flagged[0].title.startswith("3 AI Stocks")
    assert await store.recent_articles("AAPL", NOW - timedelta(hours=1)) == []
    # the same items again: nothing new
    assert await poller.ingest([roundup, fruit, good]) == []


async def test_next_due(poller: NewsPoller, clock: FakeClock) -> None:
    assert poller.next_due(clock.now()) == clock.now()
