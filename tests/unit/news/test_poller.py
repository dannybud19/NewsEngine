"""NewsPoller (BUILD_PLAN P4) [O-26, O-34, D-05, D-07]."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.config import DEFAULT_TICKERS
from newsengine.models import NewsItem
from newsengine.news.poller import FUTURE_REJECTS_KEY, NewsPoller, state_key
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


def _massive_rows(*rows: tuple[str, str, int]) -> httpx.Response:
    """(id, title, minutes relative to NOW) -> a Massive response."""
    return httpx.Response(
        200,
        json={
            "results": [
                {
                    "id": rid,
                    "publisher": {"name": "Investing.com", "homepage_url": "https://investing.com"},
                    "title": title,
                    "published_utc": (NOW + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "article_url": f"https://www.investing.com/news/{rid}",
                    "tickers": ["NVDA"],
                }
                for rid, title, m in rows
            ],
            "status": "OK",
        },
    )


@respx.mock
async def test_late_indexed_items_are_kept_and_deduped(
    clock: FakeClock, store: InMemoryStore
) -> None:
    """Massive indexes hourly: an item published at T-20m that first shows up at T+19m is
    still asked for (overlap >= 70 min from our last poll), and repeats are deduped."""
    client = httpx.AsyncClient()
    media = FailoverChain(
        [MassiveNews(client, KEY, clock=clock)], clock=clock, retry=RetryConfig(attempts=1)
    )
    p = NewsPoller([], media, store, RelevanceGate(DEFAULT_TICKERS), clock)
    assert p.overlap("massive_news") >= timedelta(minutes=70)
    route = respx.get(MASSIVE).mock(return_value=_massive_rows(("a", "Nvidia wins deal", -30)))
    first = await p.tick()
    assert [a.title for a in first] == ["Nvidia wins deal"]
    clock.advance(19 * 60)  # next Massive poll (15 min + jitter); the late item appears
    route.mock(
        return_value=_massive_rows(
            ("a", "Nvidia wins deal", -30), ("b", "Nvidia late story indexed late", -20)
        )
    )
    second = await p.tick()
    assert route.call_count == 10  # 5 tickers x 2 polls
    gte = route.calls[-1].request.url.params["published_utc.gte"]
    assert gte <= (NOW - timedelta(minutes=70)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert [a.title for a in second] == ["Nvidia late story indexed late"]  # "a" deduped
    assert len(await store.recent_articles("NVDA", NOW - timedelta(hours=2))) == 2


@respx.mock
async def test_future_items_logged_and_kept_within_tolerance(
    clock: FakeClock, store: InMemoryStore
) -> None:
    client = httpx.AsyncClient()
    media = FailoverChain(
        [MassiveNews(client, KEY, clock=clock)], clock=clock, retry=RetryConfig(attempts=1)
    )
    p = NewsPoller([], media, store, RelevanceGate(DEFAULT_TICKERS), clock)
    respx.get(MASSIVE).mock(
        return_value=_massive_rows(
            ("soon", "Nvidia item four minutes ahead", 4),
            ("tz", "Nvidia item with a timezone bug", 5 * 60),
        )
    )
    with capture_logs() as logs:
        new = await p.tick()
    assert [a.title for a in new] == ["Nvidia item four minutes ahead"]
    warnings = [e for e in logs if e["event"] == "news.future_timestamp"]
    assert len(warnings) == 1 and warnings[0]["log_level"] == "warning"
    assert "published_utc.lte" not in respx.calls.last.request.url.params


@respx.mock
async def test_ir_feed_outage_keeps_its_own_watermark(
    poller: NewsPoller, clock: FakeClock, store: InMemoryStore
) -> None:
    routes = Routes()
    routes.ir_nvda.mock(return_value=httpx.Response(503))
    await poller.tick()  # NVDA feed down, AMZN feed fine: the shared watermark advances
    clock.advance(3 * 3600)  # the outage lasts 3 h, far past the 30 min overlap
    routes.ir_nvda.mock(return_value=_ok("ir_rss", "nvda.xml"))
    new = await poller.tick()
    titles = [a.title for a in new]
    # the 21:20 NVDA release (before the shared watermark minus overlap) is not lost
    assert "NVIDIA Announces Financial Results for Fourth Quarter and Fiscal 2027" in titles
    st = await store.get_ingest_state(state_key("ir_rss"))
    assert st is not None and st.cursor is None  # nothing owed any more


@respx.mock
async def test_ir_cursor_survives_restart(clock: FakeClock, store: InMemoryStore) -> None:
    routes = Routes()
    routes.ir_nvda.mock(return_value=httpx.Response(503))

    def make() -> NewsPoller:
        client = httpx.AsyncClient()
        ir = IrRss(client, {"NVDA": [NVDA_FEED], "AMZN": [AMZN_FEED]}, clock=clock)
        media = FailoverChain([YahooRss(client, clock=clock)], clock=clock, retry=RetryConfig(1))
        return NewsPoller([ir], media, store, RelevanceGate(DEFAULT_TICKERS), clock)

    await make().tick()
    st = await store.get_ingest_state(state_key("ir_rss"))
    assert st is not None and st.cursor is not None and NVDA_FEED in st.cursor
    clock.advance(3 * 3600)
    routes.ir_nvda.mock(return_value=_ok("ir_rss", "nvda.xml"))
    new = await make().tick()  # a fresh process restores the per-feed cursor
    assert any(a.title.startswith("NVIDIA Announces Financial Results") for a in new)


# ------------------------------------------------------------ O-60(a): future-dated rejects
def _item(url: str, title: str, minutes_ahead: float, clock: FakeClock) -> NewsItem:
    return NewsItem(
        provider="massive_news",
        provider_id=url.rsplit("/", 1)[-1],
        url=url,
        headline=title,
        outlet_label="Reuters",
        published_at=NOW + timedelta(minutes=minutes_ahead),
        first_seen_at=clock.now(),
        tickers=("NVDA",),
    )


def _bare_poller(store: InMemoryStore, clock: FakeClock) -> NewsPoller:
    media: FailoverChain = FailoverChain([], clock=clock, retry=RetryConfig(attempts=1))
    return NewsPoller([], media, store, RelevanceGate(DEFAULT_TICKERS), clock)


async def test_future_rejected_url_never_surfaces_later(
    clock: FakeClock, store: InMemoryStore
) -> None:
    """A provider stamps an item 5 hours ahead (timezone bug). Five hours later the same item
    passes the future check; it must not come out as fresh breaking news."""
    url = "https://www.reuters.com/markets/nvidia-tz-bug"
    p = _bare_poller(store, clock)
    assert await p.ingest([_item(url, "Nvidia item with a timezone bug", 300, clock)]) == []
    clock.advance(5 * 3600)
    with capture_logs() as logs:
        again = await p.ingest(
            [
                _item(url + "?utm_source=x", "Nvidia item with a timezone bug", 300, clock),
                _item(url + "-2", "Nvidia signs a different deal", 299, clock),
            ]
        )
    assert [a.title for a in again] == ["Nvidia signs a different deal"]
    assert [e["event"] for e in logs].count("news.future_reject_suppressed") == 1
    assert await store.recent_articles("NVDA", NOW - timedelta(hours=2)) == again


async def test_future_rejects_survive_a_restart(clock: FakeClock, store: InMemoryStore) -> None:
    url = "https://www.reuters.com/markets/nvidia-tz-bug"
    first = _bare_poller(store, clock)
    assert await first.ingest([_item(url, "Nvidia item with a timezone bug", 300, clock)]) == []
    assert await store.get_ingest_state(FUTURE_REJECTS_KEY) is not None
    clock.advance(5 * 3600)
    second = _bare_poller(store, clock)  # same store, new process
    # the provider "fixed" the stamp: still not fresh news
    assert await second.ingest([_item(url, "Nvidia item with a timezone bug", 0, clock)]) == []


async def test_future_rejects_are_forgotten_after_the_ttl(
    clock: FakeClock, store: InMemoryStore
) -> None:
    p = _bare_poller(store, clock)
    url = "https://www.reuters.com/markets/nvidia-tz-bug"
    await p.ingest([_item(url, "Nvidia item with a timezone bug", 300, clock)])
    clock.advance(31 * 86400)
    await p.ingest(
        [_item(url + "-other", "Nvidia other item from the future", 60 * 24 * 40, clock)]
    )
    st = await store.get_ingest_state(FUTURE_REJECTS_KEY)
    assert st is not None and st.cursor is not None
    assert len(json.loads(st.cursor)) == 1  # only the new reject is left


async def test_future_reject_expired_during_a_long_shutdown_is_not_refreshed(
    clock: FakeClock, store: InMemoryStore
) -> None:
    """Review round 1, finding 8: expiry runs before the lookup. The first ingest after 31
    days away sees the same URL again; the old entry is gone, so it is judged afresh."""
    url = "https://www.reuters.com/markets/nvidia-tz-bug"
    await _bare_poller(store, clock).ingest([_item(url, "Nvidia item, timezone bug", 300, clock)])
    clock.advance(31 * 86400)
    late = _bare_poller(store, clock)  # the first ingest after the long shutdown
    item = _item(url, "Nvidia item, timezone bug", 0, clock).model_copy(
        update={"published_at": clock.now() - timedelta(minutes=1)}
    )
    assert [a.title for a in await late.ingest([item])] == ["Nvidia item, timezone bug"]
    st = await store.get_ingest_state(FUTURE_REJECTS_KEY)
    assert st is not None and json.loads(st.cursor or "{}") == {}


async def test_future_rejects_reloaded_after_a_degraded_start(tmp_path: Path) -> None:
    """Review round 1, finding 3. Mongo holds a +5 h reject. The engine restarts while Mongo
    is down, the poller ingests (nothing, then an unrelated future item) and Mongo comes
    back. Five hours later the first URL must still be suppressed, the one seen offline
    too, and Mongo ends up with both."""
    from newsengine.localdb import LocalDB
    from newsengine.store.durable import DurableStore, StoreMode
    from newsengine.store.mongo import MongoStore
    from tests.fakes.fake_mongo import FakeMongo

    fake = FakeMongo()
    clock = FakeClock(NOW)
    url = "https://www.reuters.com/markets/nvidia-tz-bug"
    offline_url = "https://www.reuters.com/markets/nvidia-seen-offline"

    def make(db: LocalDB) -> DurableStore:
        remote = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
        return DurableStore(remote, InMemoryStore(), db, clock, tickers=["NVDA"])

    db = LocalDB(tmp_path / "one.sqlite3")
    first = make(db)
    await first.init()
    assert await _bare_poller(first, clock).ingest([_item(url, "Nvidia tz bug", 300, clock)]) == []
    await first.drain()
    assert first.outbox_depth() == 0
    db.close()

    fake.server.down = True
    db2 = LocalDB(tmp_path / "two.sqlite3")  # no local state survived either
    store = make(db2)
    await store.init()
    assert store.mode is StoreMode.DEGRADED
    p = _bare_poller(store, clock)
    assert await p.ingest([]) == []
    assert await p.ingest([_item(offline_url, "Nvidia seen offline", 300, clock)]) == []
    fake.server.down = False
    await store.drain()
    assert store.mode is StoreMode.MONGO
    clock.advance(5 * 3600)
    again = await p.ingest(
        [
            _item(url, "Nvidia tz bug", 300, clock),
            _item(offline_url, "Nvidia seen offline", 300, clock),
            _item(url + "-2", "Nvidia signs a different deal", 299, clock),
        ]
    )
    assert [a.title for a in again] == ["Nvidia signs a different deal"]
    await store.drain()
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=fake)
    kept = await remote.get_ingest_state(FUTURE_REJECTS_KEY)
    assert kept is not None and len(json.loads(kept.cursor or "{}")) == 2
    db2.close()


# ------------------------------------------------------------ B6: retries and log lines
async def _run_minutes(p: NewsPoller, clock: FakeClock, minutes: int) -> list[float]:
    """Drive the poller the way the engine does; returns the seconds between polls."""
    end, waits = clock.now() + timedelta(minutes=minutes), []
    while clock.now() < end:
        await p.tick()
        wait = max(1.0, (p.next_due(clock.now()) - clock.now()).total_seconds())
        waits.append(wait)
        clock.advance(wait)
    return waits


@respx.mock
async def test_dead_sources_are_retried_each_minute_and_logged_once(
    poller: NewsPoller, clock: FakeClock
) -> None:
    routes = Routes()
    every = (routes.edgar, routes.ir_nvda, routes.ir_amzn, routes.finnhub, routes.massive)
    for r in (*every, routes.yahoo):
        r.mock(side_effect=None, return_value=httpx.Response(503))
    with capture_logs() as logs:
        waits = await _run_minutes(poller, clock, 60)
    assert max(waits) <= 60 and len(waits) <= 130  # on main: one poll a second
    warnings = [(e["event"], e["provider"]) for e in logs if e["log_level"] == "warning"]
    assert sorted(warnings) == [
        ("news.media_failed", "media"),
        ("news.primary_failed", "edgar"),
        ("news.primary_failed", "ir_rss"),
    ]
    assert len(logs) < 40
    routes.finnhub.mock(side_effect=Routes._finnhub)
    routes.edgar.mock(return_value=_ok("edgar", "getcurrent_4.atom"))
    clock.advance(16 * 60)  # past the longest breaker cooldown
    with capture_logs() as logs:
        await poller.tick()
    back = {e["provider"] for e in logs if e["event"] == "news.recovered"}
    assert back == {"media", "edgar"}


@respx.mock
async def test_spare_provider_never_causes_a_poll(poller: NewsPoller, clock: FakeClock) -> None:
    """Finnhub and Massive answer; Yahoo is only the reserve. It must not keep the loop busy,
    and once needed it does not bring back hours-old headlines as news."""
    routes = Routes()
    waits = await _run_minutes(poller, clock, 30)
    assert not routes.yahoo.called
    assert len(waits) < 80 and min(waits) > 1  # edgar alone polls every 60 to 72 s
    clock.advance(10 * 3600)
    routes.massive.mock(side_effect=None, return_value=httpx.Response(200, json={"results": []}))
    await poller.tick()
    routes.finnhub.mock(side_effect=None, return_value=httpx.Response(503))
    clock.advance(20 * 60)
    now = clock.now()
    await poller.tick()
    assert routes.yahoo.called
    assert poller.reach("yahoo_rss", NOW) >= now - timedelta(hours=3, minutes=21)


async def test_first_look_back_after_a_start_is_short(
    clock: FakeClock, store: InMemoryStore
) -> None:
    p = _bare_poller(store, clock)
    assert p.reach("edgar", NOW) == NOW - timedelta(minutes=30)
    await p.gap_done(NOW, {"edgar": NOW - timedelta(hours=9)})
    assert p.reach("edgar", NOW) == NOW - timedelta(hours=3)
    await p.hold("edgar", NOW)
    assert p.reach("edgar", NOW + timedelta(hours=1)) == NOW


@respx.mock
async def test_feed_that_was_down_in_the_gap_is_not_live_news(
    poller: NewsPoller, clock: FakeClock
) -> None:
    """NVIDIA's own feed fails during the catch-up while Amazon's works."""
    routes = Routes()
    routes.ir_nvda.mock(return_value=httpx.Response(503))
    await poller.tick()
    await poller.gap_done(NOW, {})
    clock.advance(4 * 60)
    routes.ir_nvda.mock(return_value=_ok("ir_rss", "nvda.xml"))
    gap, live = poller.split_gap(await poller.tick())
    assert any(a.title.startswith("NVIDIA Announces Financial Results") for a in gap)
    assert not any(a.source_kind == "company" for a in live)
