"""EdgarFilings adapter (BUILD_PLAN P4) [O-34, O-45]."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import respx
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.config import DEFAULT_TICKERS, NewsProviders
from newsengine.news.normalise import to_article
from newsengine.providers.base import Capability
from newsengine.providers.news.edgar import (
    GETCURRENT_URL,
    MAX_REQ_PER_S,
    EdgarFilings,
    event_type_for_items,
)
from newsengine.taxonomy import EventType, SourceKind
from tests.providers.news.conftest import fixture_bytes

UA = "NewsEngine test-user test@example.com"
CIKS = {t.symbol: t.cik for t in DEFAULT_TICKERS if t.cik}
SUBMISSIONS_NVDA = "https://data.sec.gov/submissions/CIK0001045810.json"


def _atom(name: str) -> httpx.Response:
    return httpx.Response(200, content=fixture_bytes("edgar", name))


def _mock_getcurrent() -> respx.Route:
    return respx.get(GETCURRENT_URL).mock(
        side_effect=lambda req: _atom(
            "getcurrent_8k.atom" if req.url.params["type"] == "8-K" else "getcurrent_4.atom"
        )
    )


@respx.mock
async def test_user_agent_header_required(client: httpx.AsyncClient, clock: FakeClock) -> None:
    route = _mock_getcurrent()
    with capture_logs() as logs:
        edgar = EdgarFilings(client, None, CIKS, clock=clock)
        items = await edgar.get_news(["NVDA"], clock.now() - timedelta(days=1))
    assert items == []
    assert edgar.capabilities == frozenset() and not edgar.enabled
    assert not route.called
    assert any(e["event"] == "edgar.disabled" for e in logs)
    assert EdgarFilings(client, "   ", CIKS, clock=clock).capabilities == frozenset()


@respx.mock
async def test_headers_sent(client: httpx.AsyncClient, clock: FakeClock) -> None:
    route = _mock_getcurrent()
    respx.get(SUBMISSIONS_NVDA).mock(return_value=_atom("submissions_nvda.json"))
    edgar = EdgarFilings(client, UA, CIKS, clock=clock)
    assert Capability.FILINGS in edgar.capabilities
    await edgar.get_news(["NVDA"], clock.now() - timedelta(days=1))
    req = route.calls[0].request
    assert req.headers["User-Agent"] == UA
    assert req.headers["Accept-Encoding"] == "gzip, deflate"
    assert req.url.params["action"] == "getcurrent" and req.url.params["output"] == "atom"


@respx.mock
async def test_8k_item_202_is_earnings_primary(client: httpx.AsyncClient, clock: FakeClock) -> None:
    _mock_getcurrent()
    respx.get(SUBMISSIONS_NVDA).mock(return_value=_atom("submissions_nvda.json"))
    edgar = EdgarFilings(client, UA, CIKS, clock=clock, forms=("8-K",))
    items = await edgar.get_news(["NVDA", "MSFT"], clock.now() - timedelta(hours=2))
    earnings = next(i for i in items if i.provider_id == "0001045810-26-000200")
    assert earnings.source_kind is SourceKind.FILING
    assert earnings.extra["event_type"] == EventType.EARNINGS
    assert earnings.extra["items"] == ["2.02", "9.01"]
    assert earnings.tickers == ("NVDA",)
    assert earnings.outlet_label == "SEC"
    assert earnings.published_at.isoformat() == "2026-12-17T21:05:12+00:00"
    # an 8-K whose summary lists no items: looked up in the submissions JSON (5.02)
    exec_change = next(i for i in items if i.provider_id == "0001045810-26-000201")
    assert exec_change.extra["items"] == ["5.02", "9.01"]
    assert exec_change.extra["event_type"] == EventType.EXEC_CHANGE_PLANNED


@respx.mock
async def test_form4_is_insider(client: httpx.AsyncClient, clock: FakeClock) -> None:
    _mock_getcurrent()
    edgar = EdgarFilings(client, UA, CIKS, clock=clock, forms=("4",))
    items = await edgar.get_news(["NVDA"], clock.now() - timedelta(hours=2))
    assert len(items) == 1  # reporting-owner entry and other issuers ignored
    (form4,) = items
    assert form4.extra["event_type"] == EventType.INSIDER
    assert form4.extra["form"] == "4"
    assert form4.tickers == ("NVDA",)
    assert form4.source_kind is SourceKind.FILING


@respx.mock
async def test_filters_to_watched_ciks(client: httpx.AsyncClient, clock: FakeClock) -> None:
    _mock_getcurrent()
    respx.get(SUBMISSIONS_NVDA).mock(return_value=_atom("submissions_nvda.json"))
    edgar = EdgarFilings(client, UA, CIKS, clock=clock)
    items = await edgar.get_news(CIKS.keys(), clock.now() - timedelta(days=2))
    tickers = {i.tickers[0] for i in items}
    assert tickers == {"NVDA", "MSFT"}  # ACME WIDGETS and SOME OTHER CO ignored
    assert all("ACME" not in i.headline for i in items)
    # ticker filter: only asked for MSFT
    only = await edgar.get_news(["MSFT"], clock.now() - timedelta(days=2))
    assert [i.tickers for i in only] == [("MSFT",)]
    assert only[0].extra["event_type"] == EventType.OTHER  # 8.01


@respx.mock
async def test_filings_since_backfill(client: httpx.AsyncClient, clock: FakeClock) -> None:
    respx.get(SUBMISSIONS_NVDA).mock(return_value=_atom("submissions_nvda.json"))
    edgar = EdgarFilings(client, UA, CIKS, clock=clock)
    items = await edgar.filings_since("NVDA", clock.now() - timedelta(days=3))
    assert [i.extra["form"] for i in items] == ["8-K", "4"]
    assert items[0].extra["event_type"] == EventType.EXEC_CHANGE_PLANNED
    assert items[1].extra["event_type"] == EventType.INSIDER
    assert items[0].url.endswith("/1045810/000104581026000201/nvda-20261217.htm")


def test_item_mapping_most_severe_wins() -> None:
    assert event_type_for_items(["2.02", "9.01"]) is EventType.EARNINGS
    assert event_type_for_items(["1.01", "2.02"]) is EventType.EARNINGS
    assert event_type_for_items(["9.01"]) is EventType.OTHER
    assert event_type_for_items([]) is EventType.OTHER


def test_rate_limit_config_under_sec_limit() -> None:
    per_minute = NewsProviders().limits["edgar"].per_minute
    assert per_minute is not None and per_minute / 60 <= MAX_REQ_PER_S


@respx.mock
async def test_amendments_kept_and_marked(client: httpx.AsyncClient, clock: FakeClock) -> None:
    respx.get(GETCURRENT_URL).mock(return_value=_atom("getcurrent_amendments.atom"))
    edgar = EdgarFilings(client, UA, CIKS, clock=clock, forms=("4",))
    (form4a,) = await edgar.get_news(["NVDA"], clock.now() - timedelta(hours=2))
    assert form4a.extra["form"] == "4/A" and form4a.extra["amendment"] is True
    assert form4a.extra["event_type"] == EventType.INSIDER
    assert "amendment" in form4a.headline
    edgar8 = EdgarFilings(client, UA, CIKS, clock=clock, forms=("8-K",))
    (k8a,) = await edgar8.get_news(["NVDA"], clock.now() - timedelta(hours=2))
    assert k8a.extra["form"] == "8-K/A" and k8a.extra["amendment"] is True
    assert k8a.extra["event_type"] == EventType.EARNINGS
    art = to_article(k8a, clock)
    assert art is not None and "amendment" in art.flags


@respx.mock
async def test_backfill_keeps_amendments(client: httpx.AsyncClient, clock: FakeClock) -> None:
    subs = json.loads(fixture_bytes("edgar", "submissions_nvda.json"))
    subs["filings"]["recent"]["form"][1] = "4/A"
    respx.get(SUBMISSIONS_NVDA).mock(return_value=httpx.Response(200, json=subs))
    edgar = EdgarFilings(client, UA, CIKS, clock=clock)
    items = await edgar.filings_since("NVDA", clock.now() - timedelta(days=3))
    amended = next(i for i in items if i.extra["form"] == "4/A")
    assert amended.extra["amendment"] is True
    assert amended.extra["event_type"] == EventType.INSIDER
    assert not items[0].extra["amendment"]


class _CountingLimiter:
    def __init__(self) -> None:
        self.entered = 0

    async def __aenter__(self) -> None:
        self.entered += 1

    async def __aexit__(self, *exc: object) -> None:
        return None


@respx.mock
async def test_limiter_counts_every_http_request(fake_clock: FakeClock) -> None:
    """O-60(b): one poll is 2 getcurrent calls plus a submissions lookup; each takes a token."""
    feeds = _mock_getcurrent()
    subs = respx.get(url__startswith="https://data.sec.gov/submissions/").mock(
        return_value=httpx.Response(200, content=fixture_bytes("edgar", "submissions_nvda.json"))
    )
    limiter = _CountingLimiter()
    async with httpx.AsyncClient() as client:
        p = EdgarFilings(client, UA, CIKS, clock=fake_clock, limiter=limiter)
        await p.get_news(list(CIKS), fake_clock.now() - timedelta(days=30))
        assert feeds.call_count == 2
        assert limiter.entered == feeds.call_count + subs.call_count
        await p.filings_since("NVDA", fake_clock.now() - timedelta(days=30))
        assert limiter.entered == feeds.call_count + subs.call_count >= 3


@respx.mock
async def test_limiter_counts_redirect_hops_with_the_production_client(
    fake_clock: FakeClock,
) -> None:
    """Review round 1, finding 7: the production client follows redirects, and every hop is
    an outbound request to the SEC. A same-host 302 on the submissions lookup costs a token
    too: tokens == HTTP requests, with nothing counted per poll."""
    from newsengine.providers.http import make_client

    feeds = _mock_getcurrent()
    moved = "https://data.sec.gov/submissions/moved.json"
    target = respx.get(moved).mock(
        return_value=httpx.Response(200, content=fixture_bytes("edgar", "submissions_nvda.json"))
    )
    first = respx.get(url__regex=r"https://data\.sec\.gov/submissions/CIK\d+\.json").mock(
        return_value=httpx.Response(302, headers={"Location": moved})
    )
    limiter = _CountingLimiter()
    async with make_client("edgar") as client:
        p = EdgarFilings(client, UA, CIKS, clock=fake_clock, limiter=limiter)
        await p.get_news(list(CIKS), fake_clock.now() - timedelta(days=30))
        await p.filings_since("NVDA", fake_clock.now() - timedelta(days=30))
    assert first.call_count >= 1 and target.call_count == first.call_count
    assert len(respx.calls) == feeds.call_count + first.call_count + target.call_count
    assert limiter.entered == len(respx.calls)
