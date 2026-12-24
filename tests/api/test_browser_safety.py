"""Host names, headers, ``/ui``, ``since`` and the price line [O-05, O-89]."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from newsengine.api import views as views_mod
from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.engine.pipeline import Engine
from tests.fakes.market import FakeMarket, FakeNews, et, make_engine

START = et(2026, 12, 16, 9, 25)


@pytest.fixture
async def engine() -> AsyncIterator[Engine]:
    clock = FakeClock(START)
    market = FakeMarket(clock)
    for outlet, host in (("Reuters", "reuters.com"), ("CNBC", "cnbc.com")):
        market.add_news(
            FakeNews(
                "NVDA",
                START + timedelta(minutes=2),
                "Nvidia preliminary quarterly revenue misses estimates",
                f"https://{host}/nv",
                outlet,
            )
        )
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(START + timedelta(minutes=12))
    yield eng
    await eng.stop()


def client(eng: Engine, base: str = "http://localhost") -> httpx.AsyncClient:
    app = create_app(eng.settings, engine=eng)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base)


@pytest.mark.parametrize(
    ("host", "status"),
    [
        ("127.0.0.1:8787", 200),
        ("localhost:9991", 200),  # NE_API__PORT, Docker: any port
        ("[::1]:8787", 200),
        ("LOCALHOST", 200),
        ("evil.example", 400),
        ("evil.example:8787", 400),
        ("www.localhost", 400),
        ("localhost.evil.example", 400),
        ("ne", 400),
        ("", 400),
    ],
)
async def test_only_loopback_names_are_answered(engine: Engine, host: str, status: int) -> None:
    async with client(engine) as c:
        for path in ("/healthz", "/alerts", "/ui/"):
            r = await c.get(path, headers={"Host": host}, follow_redirects=False)
            assert r.status_code == status, path


async def test_ui_is_served_under_a_strict_policy(engine: Engine) -> None:
    async with client(engine, "http://127.0.0.1:8787") as c:
        home = await c.get("/")
        assert home.is_redirect and home.headers["location"] == "/ui/"
        page = await c.get("/ui/")
        missing = await c.get("/ui/nope.js")
        outside = await c.get("/ui/..%2f..%2fconfig.py")
        data = await c.get("/state")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert missing.status_code == outside.status_code == 404
    for r in (page, missing):
        policy = dict(
            p.strip().split(" ", 1) for p in r.headers["content-security-policy"].split(";")
        )
        assert policy["default-src"] == "'none'" and policy["frame-ancestors"] == "'none'"
        assert policy["script-src"] == policy["style-src"] == policy["connect-src"] == "'self'"
        assert "unsafe" not in str(policy) and "http" not in str(policy)
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["x-content-type-options"] == "nosniff"
    assert data.headers["cache-control"] == "no-store"
    assert data.headers["x-content-type-options"] == "nosniff"
    assert not any(h.startswith("access-control") for h in data.headers)


async def test_since_without_a_zone_is_utc_and_bad_dates_are_422(engine: Engine) -> None:
    paths = ("/alerts", "/stories", "/digest", "/tickers/NVDA/prices")
    async with client(engine) as c:
        for path in paths:
            naive = await c.get(path, params={"since": "2026-12-16T14:30:00"})
            aware = await c.get(path, params={"since": "2026-12-16T09:30:00-05:00"})
            assert naive.status_code == aware.status_code == 200, path
            assert naive.json() == aware.json(), path
            for bad in ("0001-01-01", "9999-12-31T23:59:59", "9999-12-31T23:59:59-12:00", "x"):
                assert (await c.get(path, params={"since": bad})).status_code == 422, (path, bad)


async def test_price_line_has_sessions_and_follows_since(engine: Engine) -> None:
    async with client(engine) as c:
        full: dict[str, Any] = (await c.get("/tickers/nvda/prices")).json()
        points = full["points"]
        last = points[-1]["t"]
        tail = (await c.get("/tickers/NVDA/prices", params={"since": last})).json()
        now = (await c.get("/tickers/NVDA")).json()
        unknown = await c.get("/tickers/TSLA/prices")
    assert full["symbol"] == "NVDA" and full["truncated"] is False
    times = [datetime.fromisoformat(p["t"]) for p in points]
    assert len(times) >= 10 and times == sorted(times)
    opening = et(2026, 12, 16, 9, 30)
    assert all(
        p["s"] == ("pre" if t < opening else "regular") for p, t in zip(points, times, strict=True)
    )
    assert {p["s"] for p in points} == {"pre", "regular"}
    assert tail["points"] == points[-1:]  # the last point again: a newer poll can replace it
    assert points[-1]["p"] == now["price"]
    assert unknown.status_code == 404


async def test_price_line_is_bounded_and_says_so(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(views_mod, "MAX_PRICE_POINTS", 4)
    async with client(engine) as c:
        r = (await c.get("/tickers/NVDA/prices")).json()
    assert r["truncated"] is True and len(r["points"]) == 4
    newest = engine.book.history("NVDA", limit=1)[0][0]
    assert datetime.fromisoformat(r["points"][-1]["t"]) == newest


async def test_story_lists_every_link(engine: Engine) -> None:
    async with client(engine) as c:
        stories = (await c.get("/stories", params={"ticker": "NVDA"})).json()["items"]
    urls = {s["url"] for story in stories for s in story["sources"]}
    assert urls == {"https://reuters.com/nv", "https://cnbc.com/nv"}
    assert all(s["headline"] for story in stories for s in story["sources"])


def test_history_is_read_only_for_an_unknown_ticker() -> None:
    clock = FakeClock(datetime(2026, 12, 16, 15, 0, tzinfo=UTC))
    eng = make_engine(clock, FakeMarket(clock))
    assert eng.book.history("ZZZZ", limit=10) == [] and "ZZZZ" not in eng.book.tickers
    eng.localdb.close()
