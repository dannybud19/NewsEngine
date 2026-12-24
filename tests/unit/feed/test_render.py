"""Terminal feed: line format, loud warnings, reconnect loop (P8b, ARCH 13.1) [D-02, D-15]."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from rich.console import Console

from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.engine.pipeline import Engine
from newsengine.feed import digest_url, run
from newsengine.feed.render import FeedState, render
from newsengine.models import (
    Alert,
    AlertKind,
    Confidence,
    Corroboration,
    Direction,
    ReferenceType,
    Session,
    SourceRef,
    Tier,
)
from tests.fakes.market import FakeMarket, et, make_engine

T = datetime(2026, 12, 16, 14, 31, 5, tzinfo=UTC)


@pytest.fixture
def eng() -> Iterator[Engine]:
    clock = FakeClock(et(2026, 12, 16, 10, 0))
    engine = make_engine(clock, FakeMarket(clock))
    yield engine
    engine.localdb.close()


def _alert(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "al_1",
        "tier": Tier.INTERRUPT,
        "kind": AlertKind.NEWS_AND_MOVE,
        "tickers": ["NVDA"],
        "story_id": "st_1",
        "session_day": T.date(),
        "move_pct": -5.2,
        "ref_price": 180.0,
        "reference_type": ReferenceType.PREV_REGULAR_CLOSE,
        "session": Session.REGULAR,
        "direction": Direction.DOWN,
        "corroboration": Corroboration.CONFIRMED,
        "reason": "US widens chip export curbs to cover H20",
        "sources": [
            SourceRef(url="https://reuters.com/a", headline="h", outlet="Reuters"),
            SourceRef(url="https://bloomberg.com/a", headline="h", outlet="Bloomberg"),
        ],
        "created_at": T,
        "updated_at": T,
    }
    base.update(kw)
    return Alert(**base).model_dump(mode="json")


def _plain(markup: str) -> str:
    buf = io.StringIO()
    Console(file=buf, width=250, color_system=None, highlight=False).print(markup)
    return buf.getvalue()


# ---------------------------------------------------------------- acceptance
def test_alert_line_format() -> None:
    line = render("alert", _alert(), tz=UTC)
    assert line is not None
    text = _plain(line)
    assert text.startswith("14:31:05  NVDA")
    assert "-5.2%" in text and "REG" in text
    assert "US widens chip export curbs to cover H20 (Reuters, Bloomberg)" in text
    assert text.rstrip().endswith("[alert]")
    assert "[red] -5.2%[/]" in line  # colour by sign: down is red
    assert "unconfirmed" not in text and "EXT" not in text

    up = render("alert", _alert(move_pct=4.3, direction=Direction.UP), tz=UTC)
    assert up is not None and "[green] +4.3%[/]" in up

    ext = render(
        "alert_deferred",
        _alert(
            session=Session.POST,
            extended=True,
            tier=Tier.DIGEST_PRIORITY,
            deferred=True,
            confidence=Confidence.LOW,
        ),
        tz=UTC,
    )
    assert ext is not None
    plain = _plain(ext)
    assert "POST" in plain and "EXT" in plain and "low-conf" in plain  # D-16
    assert plain.rstrip().endswith("[deferred]")

    single = render("alert", _alert(corroboration=Corroboration.SINGLE_SOURCE), tz=UTC)
    assert single is not None and "unconfirmed" in _plain(single)  # O-38

    upd = render(
        "alert_updated", _alert(updated_at=datetime(2026, 12, 16, 14, 40, tzinfo=UTC)), tz=UTC
    )
    assert upd is not None
    assert _plain(upd).startswith("14:40:00") and _plain(upd).rstrip().endswith("[updated]")


def test_disconnected_or_all_stale_is_loud() -> None:
    st = FeedState()
    down = st.disconnected("cannot reach http://127.0.0.1:8787/stream", 3.0)
    assert down is not None and "STREAM DOWN" in _plain(down)
    assert st.disconnected("again", 6.0) is None  # one line per outage, not one per retry
    back = st.connected()
    assert back is not None and "STREAM BACK" in _plain(back)
    assert st.connected() is None

    snap = {
        "tickers": [
            {"symbol": "NVDA", "stale": False},
            {"symbol": "AAPL", "stale": True},
        ]
    }
    assert st.apply("snapshot", snap) is None
    loud = st.apply("status", {"kind": "staleness", "ticker": "NVDA", "stale": True})
    assert loud is not None and "ALL 2 TICKERS STALE" in _plain(loud)
    assert st.apply("status", {"kind": "staleness", "ticker": "AAPL", "stale": True}) is None
    again = st.apply("ticker", {"symbol": "AAPL", "stale": False, "price": 1.0})
    assert again is not None and "fresh again" in _plain(again)
    assert st.apply("alert", {"x": 1}) is None


def test_all_stale_on_connect_is_loud() -> None:
    st = FeedState()
    line = st.apply("snapshot", {"tickers": [{"symbol": "NVDA", "stale": True}]})
    assert line is not None and "ALL 1 TICKERS STALE" in _plain(line)


# ---------------------------------------------------------------- other lines
def test_other_event_lines() -> None:
    view = {
        "symbol": "AAPL",
        "price": 250.1,
        "as_of": T.isoformat(),
        "stale": False,
        "session": "regular",
        "move_day_pct": 0.4,
    }
    tick = render("ticker", view, tz=UTC)
    assert tick is not None
    assert _plain(tick).startswith("14:31:05  AAPL    +0.4%  REG   250.10")

    snap = render(
        "snapshot",
        {
            "tickers": [
                view,
                {**view, "symbol": "NVDA", "stale": True, "age_s": 900, "extended": True},
                {"symbol": "MSFT", "session": "pre"},
            ]
        },
        tz=UTC,
    )
    assert snap is not None
    text = _plain(snap)
    assert "connected: 3 tickers" in text
    assert "stale 15m" in text and "EXT" in text and "no price yet" in text

    digest = render(
        "digest",
        {
            "created_at": T.isoformat(),
            "reason": "wake",
            "items": [
                {"ticker": "MSFT", "one_line": "Q2 revenue beat", "move_pct": 6.1},
                {"ticker": "NVDA", "headline": "Analyst cut", "unconfirmed": True},
            ],
        },
        tz=UTC,
    )
    assert digest is not None
    text = _plain(digest)
    assert "DIGEST while you were away: 2 items (MSFT, NVDA)" in text
    assert "Q2 revenue beat" in text and "unconfirmed" in text

    empty = render("digest", {"reason": "on_demand", "items": [], "note": "nothing pending"})
    assert empty is not None and "nothing pending" in _plain(empty)

    status = render("status", {"kind": "offline", "at": T.isoformat(), "hosts": 3}, tz=UTC)
    assert status is not None and "status: offline hosts=3" in _plain(status)
    assert "fetching the digest" in _plain(render("resync", {"reason": "gap"}) or "")
    assert render("", {"a": 1}) is None and render("alert", None) is None
    assert "mystery" in _plain(render("mystery", {"a": 1}) or "")


def test_markup_in_text_is_escaped() -> None:
    line = render("alert", _alert(reason="[bold]not markup[/bold]"), tz=UTC)
    assert line is not None and "[bold]not markup[/bold]" in _plain(line)


def test_digest_url() -> None:
    assert digest_url("http://127.0.0.1:8787/stream") == "http://127.0.0.1:8787/digest"
    assert digest_url("http://h:1/stream?types=alert") == "http://h:1/digest"


# ---------------------------------------------------------------- run loop
def _console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=250, color_system=None, highlight=False), buf


async def _no_sleep(_s: float) -> None:
    await asyncio.sleep(0)


async def test_run_down_prints_one_loud_line_then_recovers(eng: Engine) -> None:
    app_transport = httpx.ASGITransport(app=create_app(eng.settings, engine=eng, test_mode=True))
    fails = {"left": 3}

    async def handler(request: httpx.Request) -> httpx.Response:
        if fails["left"]:
            fails["left"] -= 1
            raise httpx.ConnectError("refused", request=request)
        return await app_transport.handle_async_request(request)

    console, buf = _console()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://localhost"
    ) as client:
        task = asyncio.create_task(
            run(
                "http://localhost/stream?limit=2",
                console,
                client=client,
                max_events=2,
                sleep=_no_sleep,
                tz=UTC,
            )
        )
        for _ in range(1000):
            if eng.bus.subscribers:
                break
            await asyncio.sleep(0.002)
        await eng.bus.publish("alert", _alert())
        shown = await asyncio.wait_for(task, 10)
    out = buf.getvalue()
    assert shown == 2
    assert out.count("STREAM DOWN") == 1  # three failed tries, one line
    assert out.count("STREAM BACK") == 1
    assert "connected: 5 tickers" in out
    assert "ALL 5 TICKERS STALE" in out  # nothing priced yet: the feed says so loudly
    assert "US widens chip export curbs" in out


async def test_run_resumes_with_last_event_id_and_fetches_digest_on_resync(eng: Engine) -> None:
    for i in range(3):
        await eng.bus.publish("status", {"kind": "test", "n": i})
    app_transport = httpx.ASGITransport(app=create_app(eng.settings, engine=eng, test_mode=True))
    seen: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/stream":
            seen.append(request.headers.get("last-event-id"))
        return await app_transport.handle_async_request(request)

    console, buf = _console()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://localhost"
    ) as client:
        # 1st connect: snapshot (id 3) + 1 limit -> ends; 2nd connect resumes from id 3
        task = asyncio.create_task(
            run(
                "http://localhost/stream?limit=2",
                console,
                client=client,
                max_events=4,
                sleep=_no_sleep,
                tz=UTC,
            )
        )
        for _ in range(500):
            if eng.bus.subscribers:
                break
            await asyncio.sleep(0.002)
        await eng.bus.publish("status", {"kind": "test", "n": 3})  # id 4
        for _ in range(500):
            if len(seen) >= 2 and eng.bus.subscribers:
                break
            await asyncio.sleep(0.002)
        await eng.bus.publish("status", {"kind": "test", "n": 4})  # id 5
        await eng.bus.publish("status", {"kind": "test", "n": 5})  # id 6
        shown = await asyncio.wait_for(task, 10)
    assert shown == 4
    assert seen[:2] == [None, "4"]
    out = buf.getvalue()
    assert "n=3" in out and "n=4" in out and "n=5" in out


async def test_run_fetches_digest_on_resync(eng: Engine) -> None:
    await eng.bus.publish("status", {"kind": "test"})
    app_transport = httpx.ASGITransport(app=create_app(eng.settings, engine=eng, test_mode=True))
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/stream":  # a client far ahead of a restarted server
            request.headers["last-event-id"] = "99"
        return await app_transport.handle_async_request(request)

    console, buf = _console()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://localhost"
    ) as client:
        shown = await run(
            "http://localhost/stream?limit=1", console, client=client, max_events=1, sleep=_no_sleep
        )
    out = buf.getvalue()
    assert shown == 1
    assert paths == ["/stream", "/digest"]
    assert "missed too much" in out and "DIGEST" in out


async def test_feed_backoff_caps_and_resets_after_recovery() -> None:
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        if len(delays) == 6:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text="retry: 1000\n\nevent: status\ndata: {}\n\n",
            )
        raise httpx.ConnectError("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        shown = await run(console=_console()[0], client=client, max_attempts=9, sleep=sleep)
    assert shown == 1
    assert delays == [3, 6, 12, 24, 30, 30, 1, 1, 2]


async def test_feed_survives_bad_event_and_digest_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/digest":
            return httpx.Response(200, text="broken")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="event: alert\ndata: {\n\nevent: resync\ndata: {}\n\n"
            'event: status\ndata: {"kind":"recovered"}\n\n',
        )

    console, buf = _console()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        shown = await run(console=console, client=client, max_attempts=1, sleep=_no_sleep)
    assert shown == 2
    assert "invalid JSON" in buf.getvalue()
    assert "could not fetch the digest" in buf.getvalue()
    assert "recovered" in buf.getvalue()


def test_a_dead_price_shows_no_percentage() -> None:
    """The stored move is the last known one [O-84]."""
    line = render("alert", _alert(price_stale=True, move_pct=-1.2), tz=UTC)
    assert line is not None and "no live price" in line and "%" not in line
