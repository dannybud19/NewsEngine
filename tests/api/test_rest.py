"""REST API (P8a, ARCH 13) [D-02, D-04, O-32, O-38, O-39]."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from asgi_lifespan import LifespanManager
from httpx_sse import aconnect_sse

from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.cluster.embedder import HashingEmbedder
from newsengine.config import Settings
from newsengine.engine.pipeline import Engine
from newsengine.models import (
    Alert,
    AlertKind,
    Direction,
    ReferenceType,
    Session,
    SourceRef,
    Tier,
)
from newsengine.store.memory import InMemoryStore
from newsengine.summarise import FakeSummariser
from tests.fakes.market import FakeMarket, FakeNews, engine_settings, et, make_engine

D1 = (2026, 12, 16)
START = et(*D1, 9, 40)


def _client(eng: Engine) -> httpx.AsyncClient:
    app = create_app(eng.settings, engine=eng)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


async def _running(
    *, down: bool = False, minutes: int = 10, news: bool = False
) -> tuple[FakeClock, FakeMarket, Engine]:
    clock = FakeClock(START)
    market = FakeMarket(clock)
    market.down = down
    market.set_move("NVDA", et(*D1, 9, 0), 0.3)
    if news:
        market.set_move("NVDA", et(*D1, 9, 46), -2.5)
        for src, host, title in (
            ("Reuters", "reuters.com", "Nvidia preliminary quarterly revenue misses estimates"),
            ("Bloomberg", "bloomberg.com", "Nvidia says quarterly revenue came in below estimates"),
            ("CNBC", "cnbc.com", "Nvidia preliminary earnings miss analyst estimates"),
        ):
            market.add_news(FakeNews("NVDA", et(*D1, 9, 44), title, f"https://{host}/nv", src))
        market.add_news(
            FakeNews(
                "AAPL",
                et(*D1, 9, 43),
                "Apple unveils new iPad lineup",
                "https://www.theverge.com/apple-ipad",
                "The Verge",
            )
        )
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(START + timedelta(minutes=minutes))
    return clock, market, eng


@pytest.fixture
async def news_engine() -> AsyncIterator[Engine]:
    _, _, eng = await _running(news=True, minutes=15)
    yield eng
    await eng.stop()


def _alert(i: int, tier: Tier, seq: int | None) -> Alert:
    t = START + timedelta(minutes=i)
    return Alert(
        id=f"al_{i}",
        seq=seq,
        tier=tier,
        kind=AlertKind.PRICE_ONLY,
        tickers=["AMZN"],
        session_day=t.date(),
        move_pct=4.1,
        ref_price=230.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        session=Session.REGULAR,
        direction=Direction.DOWN,
        ladder_level=4,
        arm=i,
        reason="No clear news yet.",
        created_at=t,
        updated_at=t,
    )


# ---------------------------------------------------------------- health
async def test_healthz_ok_when_providers_down() -> None:
    _, market, eng = await _running(down=True)
    async with _client(eng) as c:
        r = await c.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert market.calls  # the providers really were tried, and failed
    await eng.stop()
    async with _client(eng) as c:  # a stopped engine is not alive
        assert (await c.get("/healthz")).status_code == 503


async def test_health_reports_degraded_and_quota() -> None:
    _, _, eng = await _running(minutes=5)
    async with _client(eng) as c:
        ok = (await c.get("/health")).json()
    assert ok["degraded"] is False and ok["network"]["offline"] is False
    by_name = {p["name"]: p for p in ok["providers"]}
    assert by_name["finnhub"]["kind"] == "price" and by_name["finnhub"]["active"] is True
    assert by_name["finnhub"]["quota_used"] > 0 and "quota_left" in by_name["finnhub"]
    assert by_name["finnhub_news"]["kind"] == "news"
    assert {t["symbol"] for t in ok["tickers"]} == set(eng.symbols)
    assert ok["store"]["mode"] == "memory" and ok["summariser"]["calls_today"] == 0
    assert ok["supervisor"]["alive"] is True and ok["version"]
    assert datetime.fromisoformat(ok["next_session_change"]) == et(*D1, 16, 0)
    await eng.stop()

    _, _, eng = await _running(down=True, minutes=5)
    async with _client(eng) as c:
        bad = (await c.get("/health")).json()
    assert bad["degraded"] is True
    assert bad["network"]["offline"] is True and bad["network"]["offline_since"]
    assert all(t["stale"] for t in bad["tickers"])
    await eng.stop()


# ---------------------------------------------------------------- state
async def test_state_has_staleness_and_reference_fields() -> None:
    _, _, eng = await _running(minutes=5)
    async with _client(eng) as c:
        rows = (await c.get("/state")).json()
        same = (await c.get("/tickers")).json()
    assert rows == same
    assert [r["symbol"] for r in rows] == ["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"]
    for r in rows:
        for field in ("as_of", "stale", "age_s", "provider", "session", "ref_price", "ref_time"):
            assert r[field] is not None, (r["symbol"], field)
        assert r["stale"] is False and r["session"] == "regular"
        assert r["ref_source"] == "alpaca" and r["ref_provisional"] is False
    nvda = rows[0]
    assert nvda["move_day_pct"] == pytest.approx(0.3)
    await eng.stop()


async def test_ticker_detail_404_unknown_symbol(news_engine: Engine) -> None:
    async with _client(news_engine) as c:
        missing = await c.get("/tickers/TSLA")
        detail = await c.get("/tickers/nvda")
    assert missing.status_code == 404
    assert detail.status_code == 200
    d = detail.json()
    assert d["symbol"] == "NVDA" and d["price"] and d["session_label"] == "regular"
    assert d["stale"] is False and d["as_of"]
    assert d["last_alert"]["kind"] == "early_move"
    assert d["why"] == d["last_alert"]["reason"] and d["why_source"] == "alert"
    assert len(d["top_stories"]) == 1 and d["top_stories"][0]["heavy"] is True


# ---------------------------------------------------------------- alerts
async def test_alerts_pagination_by_after_seq() -> None:
    _, _, eng = await _running(minutes=1)
    for i in range(5):
        await eng.store.add_alert(_alert(i, Tier.INTERRUPT, seq=10 + i))
    seen: list[int] = []
    after: int | None = None
    async with _client(eng) as c:
        for _ in range(5):
            params: dict[str, Any] = {"limit": 2}
            if after is not None:
                params["after_seq"] = after
            page = (await c.get("/alerts", params=params)).json()
            seen += [a["seq"] for a in page["items"]]
            after = page["next_after_seq"]
            if after is None:
                break
    assert seen == [10, 11, 12, 13, 14]
    await eng.stop()


async def test_alerts_tier_filter() -> None:
    _, _, eng = await _running(minutes=1)
    tiers = [Tier.INTERRUPT, Tier.DIGEST, Tier.DIGEST_PRIORITY, Tier.DIGEST, Tier.INTERRUPT]
    for i, t in enumerate(tiers):
        await eng.store.add_alert(_alert(i, t, seq=None if t is not Tier.INTERRUPT else i))
    async with _client(eng) as c:
        upper = (await c.get("/alerts?tier=DIGEST&tier=DIGEST_PRIORITY")).json()
        lower = (await c.get("/alerts", params={"tier": ["digest_priority"]})).json()
        bad = await c.get("/alerts?tier=LOUD")
        by_symbol = (await c.get("/alerts", params={"symbol": "amzn"})).json()
    assert {a["tier"] for a in upper["items"]} == {"digest", "digest_priority"}
    assert upper["count"] == 3
    assert [a["tier"] for a in lower["items"]] == ["digest_priority"]
    assert bad.status_code == 422
    assert by_symbol["count"] == 5
    await eng.stop()


# ---------------------------------------------------------------- stories and digest
async def test_stories_endpoint_uses_store_stories(news_engine: Engine) -> None:
    async with _client(news_engine) as c:
        page = (await c.get("/stories")).json()
        aapl = (await c.get("/stories", params={"ticker": "aapl"})).json()
    by_ticker = {s["ticker"]: s for s in page["items"]}
    assert set(by_ticker) == {"NVDA", "AAPL"}
    # the AAPL product story never alerted, but it is listed with its score [O-38]
    ipad = by_ticker["AAPL"]
    assert ipad["alerted_tier"] is None and ipad["heavy"] is False and ipad["score"] < 30
    assert aapl["count"] == 1 and aapl["items"][0]["event_type"] == "product"
    assert not [a for a in await news_engine.store.alerts(limit=100) if "AAPL" in a.tickers]
    nvda = by_ticker["NVDA"]
    assert nvda["heavy"] is True and nvda["article_count"] == 3
    assert nvda["corroboration"] == "confirmed" and nvda["first_seen_price"]


async def test_digest_since_never_calls_summariser(news_engine: Engine) -> None:
    store = news_engine.store
    rows_before = {a.id: a.delivered for a in await store.alerts(limit=100)}
    assert any(a.tier is Tier.DIGEST for a in await store.alerts(limit=100))
    summariser = news_engine.summary_service.primary
    assert isinstance(summariser, FakeSummariser)
    calls = summariser.calls
    async with _client(news_engine) as c:
        r = await c.get("/digest", params={"since": (START - timedelta(hours=1)).isoformat()})
        latest = await c.get("/digests/latest")
    assert r.status_code == 200
    d = r.json()
    assert d["reason"] == "on_demand"
    assert summariser.calls == calls  # no Claude call to answer a read [D-04, O-28]
    assert {a.id: a.delivered for a in await store.alerts(limit=100)} == rows_before
    assert await store.latest_digest() is None and latest.status_code == 404


async def test_reads_never_call_providers(clean_env: Path) -> None:
    """Every GET answered with no provider call: respx has no routes, so any HTTP request
    would fail the test [D-04]."""
    clock = FakeClock(START)
    cfg = engine_settings()
    with respx.mock(assert_all_called=False) as router:
        eng = Engine.build(
            cfg,
            clock,
            InMemoryStore(),
            summariser=FakeSummariser(clock=clock),
            embedder=HashingEmbedder(),
        )
        assert eng.providers.price and eng.providers.media  # real adapters, real transports
        await eng.start(run_children=False)
        await eng.store.add_alert(_alert(1, Tier.INTERRUPT, seq=1))
        async with _client(eng) as c:
            for path in (
                "/healthz",
                "/health",
                "/state",
                "/tickers",
                "/tickers/NVDA",
                "/stories",
                "/alerts",
                "/alerts?tier=digest",
                "/digest",
                "/digests/latest",
                "/events",
            ):
                r = await c.get(path)
                assert r.status_code in (200, 404, 503), path
        assert router.calls.call_count == 0
        await eng.stop()


async def test_events_endpoint_lists_bus_events(news_engine: Engine) -> None:
    async with _client(news_engine) as c:
        all_ = (await c.get("/events")).json()
        tail = (await c.get("/events", params={"after_seq": all_[-1]["seq"] - 1})).json()
        gap = await c.get("/events", params={"after_seq": 10_000})
    assert [e["seq"] for e in all_] == list(range(1, len(all_) + 1))
    assert "alert" in {e["type"] for e in all_}
    assert len(tail) == 1
    assert gap.status_code == 410


@pytest.mark.parametrize(
    ("reason", "outlets", "text", "count"),
    [
        ("Possible cause (2 outlets): X falls", ["bloomberg"], "X falls", 2),
        (
            "Likely cause: X files 8-K",
            ["sec", "reuters", "sec"],
            "X files 8-K",
            2,
        ),
        ("No clear cause yet. Latest headline: X", ["fool"], None, 1),
        ("No clear news yet.", [], None, None),
        ("Tariffs: possible cause (1 outlet): X", ["ft"], None, 1),
    ],
)
async def test_the_reason_also_comes_in_two_parts(
    news_engine: Engine, reason: str, outlets: list[str], text: str | None, count: int | None
) -> None:
    row = _alert(1, Tier.INTERRUPT, None).model_copy(
        update={
            "reason": reason,
            "sources": [
                SourceRef(url=f"https://n.test/{i}", headline="X", outlet=o)
                for i, o in enumerate(outlets)
            ],
        }
    )
    await news_engine.store.add_alert(row)
    async with _client(news_engine) as c:
        rows = (await c.get("/alerts", params={"symbol": "AMZN"})).json()["items"]
    found = next(r for r in rows if r["id"] == row.id)
    assert found["reason"] == reason, "the full sentence stays"
    assert found["reason_text"] == (text or reason) and found["outlet_count"] == count


ALERT_TYPES = ("alert", "alert_deferred", "alert_updated")


async def test_alert_payloads_carry_their_seq(news_engine: Engine) -> None:
    """O-72(n): an alert's ``seq`` is the bus seq of its first event, on the REST row and
    on every SSE alert frame (an ``alert_updated`` keeps the original cursor)."""
    app = create_app(news_engine.settings, engine=news_engine, test_mode=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as c:
        events = (await c.get("/events")).json()
        rows = (await c.get("/alerts")).json()["items"]
        async with aconnect_sse(
            c, "GET", f"/stream?limit={len(events)}", headers={"Last-Event-ID": "0"}
        ) as es:
            frames = [e async for e in es.aiter_sse() if e.data]
    first: dict[str, int] = {}
    for e in events:
        if e["type"] in ALERT_TYPES:
            first.setdefault(e["payload"]["id"], e["seq"])
    assert first, "the scenario must publish at least one alert"

    # REST: every alert that went on the bus carries that first seq
    by_id = {r["id"]: r for r in rows}
    assert set(first) <= set(by_id)
    for alert_id, seq in first.items():
        assert by_id[alert_id]["seq"] == seq

    # SSE: every alert frame's payload carries the same seq, and the first frame of an
    # alert has it as its event id
    sse = [f for f in frames if f.event in ALERT_TYPES]
    assert {f.json()["id"] for f in sse} == set(first)
    for f in sse:
        body = f.json()
        assert body["seq"] == first[body["id"]]
        if f.event == "alert":
            assert int(f.id) == body["seq"]


async def test_lifespan_builds_and_stops_engine(
    clean_env: Path, respx_mock: respx.MockRouter
) -> None:
    # Keyless RSS polls can start as soon as the lifespan yields. Keep them offline.
    respx_mock.route().mock(side_effect=httpx.ConnectError("offline"))
    cfg = Settings(_env_file=None, app={"state_dir": str(clean_env / "state")})  # type: ignore[call-arg]
    app = create_app(cfg, clock=FakeClock(START), store=InMemoryStore())
    async with LifespanManager(app):
        eng = app.state.engine
        assert isinstance(eng, Engine) and eng.running
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as c:
            rows = (await c.get("/state")).json()
        assert len(rows) == 5 and all(r["price"] is None and r["stale"] for r in rows)
    assert not eng.running
    assert (clean_env / "state" / "last_known.json").exists()  # saved on shutdown


async def test_empty_digest_says_why() -> None:
    _, _, eng = await _running(minutes=1)
    async with _client(eng) as c:
        d = (await c.get("/digest")).json()
    assert d["items"] == [] and d["note"].startswith("nothing pending since")
    assert "no digest-tier items" in d["note"]
    # a digest row whose story was then pushed: left out, and the note says so
    row = _alert(0, Tier.DIGEST, seq=None).model_copy(update={"story_id": "st_x"})
    row.ladder_level = None
    push = _alert(1, Tier.INTERRUPT, seq=1).model_copy(update={"story_id": "st_x"})
    push.ladder_level = None
    await eng.store.add_alert(row)
    await eng.store.add_alert(push)
    async with _client(eng) as c:
        d = await c.get("/digest", params={"since": (START - timedelta(hours=1)).isoformat()})
    body = d.json()
    assert body["items"] == [] and "already pushed" in body["note"]
    await eng.stop()


async def test_health_tracks_summary_fallbacks_and_active_embedder() -> None:
    from newsengine.cluster.embedder import MiniLMEmbedder
    from newsengine.summarise.base import SummaryRequest

    clock, _, eng = await _running(minutes=1)
    svc = eng.summary_service
    async with _client(eng) as client:
        before = (await client.get("/health")).json()
        assert before["embedder"] == "hashing"
        assert before["summariser"]["unsummarised_fallbacks"] == 0
        eng.clusterer.embedder = MiniLMEmbedder()
        svc.breaker.trip(retry_after=60)
        req = SummaryRequest(
            ticker="NVDA",
            company="Nvidia",
            session=Session.REGULAR,
            as_of=clock.now(),
            story_id="test",
            story_version="one",
        )
        await svc.summarise(req)
        after = (await client.get("/health")).json()
        assert after["embedder"] == "minilm"
        summary = after["summariser"]
        assert summary["unsummarised_fallbacks"] == 1
        assert summary["breaker"] == "open"
        assert summary["spend_today_usd"] == 0
    await eng.stop()


async def test_placeholder_edgar_contact_blocks_polling_and_explains_why() -> None:
    from dotenv import dotenv_values

    from newsengine.cli import enabled_providers
    from tests.conftest import REPO_ROOT

    ua = dotenv_values(REPO_ROOT / ".env.example")["SEC_USER_AGENT"]
    assert ua
    cfg = engine_settings(sec_user_agent=ua, providers={"news": {"primaries": ["edgar"]}})
    clock = FakeClock(START)
    market = FakeMarket(clock)
    eng = make_engine(clock, market, cfg=cfg)
    await eng.start()
    await clock.run_until(START + timedelta(minutes=5))
    async with _client(eng) as client:
        health = (await client.get("/health")).json()
    await eng.stop()
    assert market.requests and not any("sec.gov" in req.url.host for req in market.requests)
    assert not enabled_providers(cfg)["news"]["edgar"]
    status = next(p for p in health["providers"] if p["name"] == "edgar")
    assert not status["enabled"]
    assert (
        "SEC_USER_AGENT" in status["disabled_reason"] and "placeholder" in status["disabled_reason"]
    )
    assert ua not in str(health)


async def test_delivering_a_digest_does_not_change_the_last_alert() -> None:
    """A digest stamps ``updated_at`` on old rows. The page's reason line follows the newest
    alert, not the row touched last."""
    clock, _, engine = await _running()
    now = clock.now()

    def row(name: str, minutes: int, tier: Tier, **more: Any) -> Alert:
        return Alert(
            id=name,
            tier=tier,
            kind=AlertKind.NEWS_AND_MOVE,
            tickers=["AAPL"],
            story_id=name,
            session_day=now.date(),
            ref_price=100.0,
            reference_type=ReferenceType.PREV_REGULAR_CLOSE,
            session=Session.REGULAR,
            reason=name,
            created_at=now - timedelta(minutes=minutes),
            **{"updated_at": now - timedelta(minutes=minutes), **more},
        )

    await engine.store.add_alert(row("digest", 30, Tier.DIGEST, updated_at=now))
    await engine.store.add_alert(row("pushed", 20, Tier.INTERRUPT))
    told = row("told", 10, Tier.DIGEST, updated_at=now, delivered={"superseded": now})
    await engine.store.add_alert(told)
    async with _client(engine) as c:
        found = (await c.get("/tickers/AAPL")).json()
    assert found["last_alert"]["id"] == "pushed"
    await engine.stop()
