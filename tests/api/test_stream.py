"""``GET /stream`` SSE contract (P8b, ARCH 12) [O-05, D-15].

Through ``httpx.ASGITransport`` the response is only readable once it ends, so every HTTP
test here uses the ``?limit=N`` hook. The endless, reconnecting case runs against a real
uvicorn server in tests/integration/test_sse_reconnect.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from httpx_sse import ServerSentEvent, aconnect_sse

from newsengine.api.app import create_app
from newsengine.api.schemas import TickerView
from newsengine.api.stream import (
    TICKER_CHECK_S,
    Frame,
    parse_last_event_id,
    parse_types,
    stream_frames,
)
from newsengine.bus import EventBus, MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.engine.pipeline import Engine
from newsengine.models import Session
from tests.fakes.market import TICKERS, FakeMarket, engine_settings, et, make_engine

START = et(2026, 12, 16, 10, 0)


@pytest.fixture
def engine() -> Iterator[Engine]:
    clock = FakeClock(START)
    eng = make_engine(clock, FakeMarket(clock))
    yield eng
    eng.localdb.close()


def _client(eng: Engine) -> httpx.AsyncClient:
    app = create_app(eng.settings, engine=eng, test_mode=True)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


async def _events(
    eng: Engine, path: str, headers: dict[str, str] | None = None
) -> list[ServerSentEvent]:
    """Every SSE event of a finite stream (comment/retry-only frames left out)."""
    async with (
        _client(eng) as client,
        aconnect_sse(client, "GET", path, headers=headers or {}) as es,
    ):
        assert es.response.status_code == 200
        assert es.response.headers["content-type"].startswith("text/event-stream")
        return [e async for e in es.aiter_sse() if e.data]


async def _wait_subscribed(bus: EventBus, n: int = 1) -> None:
    for _ in range(2000):
        if bus.subscribers >= n:
            return
        await asyncio.sleep(0.001)
    raise AssertionError("stream never subscribed")


def _publish_n(bus: EventBus, n: int, type_: str = "alert") -> Any:
    async def go() -> None:
        for i in range(n):
            await bus.publish(type_, {"n": i})

    return go()


# ---------------------------------------------------------------- acceptance tests
async def test_fresh_connect_gets_snapshot_first(engine: Engine) -> None:
    await _publish_n(engine.bus, 2)
    task = asyncio.create_task(_events(engine, "/stream?limit=2"))
    await _wait_subscribed(engine.bus)
    await engine.bus.publish("alert", {"n": "live"})
    events = await asyncio.wait_for(task, 10)

    assert [e.event for e in events] == ["snapshot", "alert"]
    snap = events[0].json()
    assert events[0].id == "2"  # bus seq at subscribe time: a reconnect resumes after it
    assert snap["seq"] == 2
    assert [t["symbol"] for t in snap["tickers"]] == TICKERS
    assert all("stale" in t and "as_of" in t for t in snap["tickers"])
    assert events[1].id == "3"
    assert events[1].json() == {"n": "live"}


async def test_first_frame_sets_retry(engine: Engine) -> None:
    async with (
        _client(engine) as client,
        aconnect_sse(client, "GET", "/stream?limit=1") as es,
    ):
        frames = [e async for e in es.aiter_sse()]
    assert frames[0].retry == 3000
    assert frames[1].event == "snapshot"


async def test_resume_from_last_event_id(engine: Engine) -> None:
    await _publish_n(engine.bus, 5)
    events = await _events(engine, "/stream?limit=2", {"Last-Event-ID": "3"})
    assert [e.id for e in events] == ["4", "5"]
    assert [e.event for e in events] == ["alert", "alert"]  # no snapshot on resume


async def test_resume_then_live_without_gap_or_dupes(engine: Engine) -> None:
    await _publish_n(engine.bus, 3)
    task = asyncio.create_task(_events(engine, "/stream?limit=4", {"Last-Event-ID": "1"}))
    await _wait_subscribed(engine.bus)
    await _publish_n(engine.bus, 2)
    events = await asyncio.wait_for(task, 10)
    assert [e.id for e in events] == ["2", "3", "4", "5"]


async def test_gap_sends_resync(engine: Engine) -> None:
    clock = engine.clock
    engine.bus = EventBus(MemoryEventLog(maxlen=3), clock, buffer=3)
    await _publish_n(engine.bus, 10)
    events = await _events(engine, "/stream?limit=2", {"Last-Event-ID": "2"})
    assert [e.event for e in events] == ["resync", "snapshot"]
    body = events[0].json()
    assert body["reason"] == "gap" and body["last_event_id"] == 2 and body["seq"] == 10
    assert events[0].id == "10" and events[1].id == "10"  # resume from here after the digest


async def test_last_event_id_ahead_of_bus_resyncs(engine: Engine) -> None:
    """A server restarted on a fresh log: the client's id is ahead of the bus."""
    await _publish_n(engine.bus, 2)
    events = await _events(engine, "/stream?limit=1", {"Last-Event-ID": "99"})
    assert [e.event for e in events] == ["resync"]


async def test_types_filter(engine: Engine) -> None:
    await engine.bus.publish("alert", {"n": 1})
    await engine.bus.publish("status", {"n": 2})
    await engine.bus.publish("digest", {"n": 3})
    await engine.bus.publish("alert_updated", {"n": 4})
    events = await _events(engine, "/stream?limit=2&types=alert,digest", {"Last-Event-ID": "0"})
    assert [(e.event, e.id) for e in events] == [("alert", "1"), ("digest", "3")]

    repeated = await _events(
        engine, "/stream?limit=2&types=status&types=alert_updated", {"Last-Event-ID": "0"}
    )
    assert [e.event for e in repeated] == ["status", "alert_updated"]


async def test_types_filter_can_drop_snapshot_but_never_resync(engine: Engine) -> None:
    await _publish_n(engine.bus, 1)
    task = asyncio.create_task(_events(engine, "/stream?limit=1&types=alert"))
    await _wait_subscribed(engine.bus)
    await engine.bus.publish("alert", {"n": "x"})
    events = await asyncio.wait_for(task, 10)
    assert [e.event for e in events] == ["alert"]

    gap = await _events(engine, "/stream?limit=1&types=alert", {"Last-Event-ID": "50"})
    assert [e.event for e in gap] == ["resync"]


async def test_unknown_type_is_422(engine: Engine) -> None:
    async with _client(engine) as client:
        r = await client.get("/stream?types=alert,bogus&limit=1")
    assert r.status_code == 422
    assert "bogus" in r.text


async def test_stream_503_before_engine_ready() -> None:
    app = create_app(engine_settings())  # lifespan not run: no engine yet
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        r = await client.get("/stream?limit=1")
    assert r.status_code == 503


async def test_stream_unsubscribes_when_done(engine: Engine) -> None:
    await _publish_n(engine.bus, 3)
    await _events(engine, "/stream?limit=2", {"Last-Event-ID": "0"})
    assert engine.bus.subscribers == 0


# ---------------------------------------------------------------- frame-level tests
def test_parse_helpers() -> None:
    assert parse_last_event_id(None) is None
    assert parse_last_event_id("  ") is None
    assert parse_last_event_id("41") == 41
    assert parse_last_event_id("abc") == -1  # -> gap -> resync
    assert parse_last_event_id("-3") == -1
    assert parse_types(None) is None
    assert parse_types(["alert, digest", "status"]) == {"alert", "digest", "status"}
    with pytest.raises(ValueError, match="nope"):
        parse_types(["nope"])


async def test_garbage_last_event_id_resyncs(engine: Engine) -> None:
    await _publish_n(engine.bus, 1)
    events = await _events(engine, "/stream?limit=1", {"Last-Event-ID": "not-a-number"})
    assert [e.event for e in events] == ["resync"]


async def test_events_published_between_subscribe_and_backlog_not_duplicated(
    engine: Engine,
) -> None:
    """The race the subscribe-first rule exists for: an event lands after subscribe() but
    before since() reads the backlog. It is in both; it must go out exactly once."""
    bus = engine.bus
    await _publish_n(bus, 3)
    real_since = bus.since

    async def racing_since(seq: int) -> Any:
        await bus.publish("alert", {"n": "race-4"})
        await bus.publish("alert", {"n": "race-5"})
        return await real_since(seq)

    bus.since = racing_since  # type: ignore[method-assign]
    gen = stream_frames(bus, _views(engine), engine.clock, last_event_id=1, limit=5)
    task = asyncio.create_task(_collect(gen))
    await asyncio.sleep(0.01)
    await bus.publish("alert", {"n": "live-6"})
    frames = await asyncio.wait_for(task, 5)
    assert [f.id for f in frames if f.event] == ["2", "3", "4", "5", "6"]


async def test_empty_backlog_after_race_skips_queued_events(engine: Engine) -> None:
    """Client already has everything up to the bus head, but the head moved after subscribe:
    the queued copies of seqs it already has are skipped."""
    bus = engine.bus
    await _publish_n(bus, 2)
    real_since = bus.since

    async def racing_since(seq: int) -> Any:
        await bus.publish("alert", {"n": 3})
        return await real_since(seq)

    bus.since = racing_since  # type: ignore[method-assign]
    gen = stream_frames(bus, _views(engine), engine.clock, last_event_id=3, limit=1)
    task = asyncio.create_task(_collect(gen))
    await asyncio.sleep(0.01)
    await bus.publish("alert", {"n": 4})
    frames = await asyncio.wait_for(task, 5)
    assert [f.id for f in frames if f.event] == ["4"]


async def test_lagged_subscriber_ends_stream(engine: Engine) -> None:
    bus = EventBus(MemoryEventLog(), engine.clock, queue_size=2)
    engine.bus = bus
    gen = stream_frames(bus, _views(engine), engine.clock, last_event_id=0)
    first = await gen.__anext__()  # hello frame; now subscribed
    assert first.retry == 3000
    await _publish_n(bus, 5)  # queue of 2 overflows: the subscriber is dropped
    assert bus.dropped == 1
    # the backlog (read after subscribing) still delivers every event once, then the
    # stream ends instead of waiting on a dead queue: the client reconnects from id 5
    rest = await asyncio.wait_for(_collect(gen), 5)
    assert [f.id for f in rest] == ["1", "2", "3", "4", "5"]
    assert bus.subscribers == 0


async def test_lagged_while_live_ends_stream_after_drain(engine: Engine) -> None:
    bus = EventBus(MemoryEventLog(), engine.clock, queue_size=2)
    engine.bus = bus
    gen = stream_frames(bus, _views(engine), engine.clock, last_event_id=0)
    await gen.__anext__()  # hello
    nxt = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0.01)  # backlog read (empty); now waiting on the live queue
    await _publish_n(bus, 5)
    first = await asyncio.wait_for(nxt, 2)
    rest = await asyncio.wait_for(_collect(gen), 5)
    assert [f.id for f in [first, *rest]] == ["1", "2"]  # then it ends: client resumes at 2
    assert bus.subscribers == 0


class _FakeViews:
    """Just enough of ``Views`` for ``ticker`` events: a settable price per symbol."""

    def __init__(self, engine: Engine, prices: dict[str, float | None]) -> None:
        self.engine = engine
        self.prices = prices

    async def state(self) -> list[TickerView]:
        return [
            TickerView(
                symbol=s,
                price=p,
                session=Session.REGULAR,
                session_label="regular",
                stale=False,
                as_of=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
            )
            for s, p in self.prices.items()
        ]


async def test_ticker_events_on_quarter_percent_move_at_most_every_30s(engine: Engine) -> None:
    clock = engine.clock
    assert isinstance(clock, FakeClock)
    views = _FakeViews(engine, {"NVDA": 100.0, "AAPL": 200.0, "MSFT": None})
    gen = stream_frames(engine.bus, views, clock)  # type: ignore[arg-type]
    assert (await gen.__anext__()).retry == 3000
    snap = await gen.__anext__()
    assert snap.event == "snapshot"

    nxt = asyncio.ensure_future(gen.__anext__())
    views.prices.update(NVDA=100.2, AAPL=200.0)  # 0.2%: below the bar
    for _ in range(8):  # 40 s of checks
        clock.advance(TICKER_CHECK_S)
        await clock.settle()
    assert not nxt.done()

    views.prices["NVDA"] = 100.3  # 0.3% vs the snapshot value
    clock.advance(TICKER_CHECK_S)
    await clock.settle()
    f = await asyncio.wait_for(nxt, 2)
    assert (f.event, f.id, f.data["symbol"], f.data["price"]) == ("ticker", None, "NVDA", 100.3)

    nxt = asyncio.ensure_future(gen.__anext__())
    views.prices["NVDA"] = 101.0  # big move, but within 30 s of the last one sent
    for _ in range(5):  # 25 s
        clock.advance(TICKER_CHECK_S)
        await clock.settle()
    assert not nxt.done()
    views.prices["MSFT"] = 480.0  # first price ever for MSFT goes out at once
    clock.advance(TICKER_CHECK_S)
    await clock.settle()
    got = [await asyncio.wait_for(nxt, 2), await asyncio.wait_for(gen.__anext__(), 2)]
    assert sorted(g.data["symbol"] for g in got) == ["MSFT", "NVDA"]
    await gen.aclose()
    assert engine.bus.subscribers == 0


async def test_ticker_events_can_be_filtered_out(engine: Engine) -> None:
    clock = engine.clock
    assert isinstance(clock, FakeClock)
    views = _FakeViews(engine, {"NVDA": 100.0})
    gen = stream_frames(engine.bus, views, clock, types=frozenset({"alert"}))  # type: ignore[arg-type]
    await gen.__anext__()
    nxt = asyncio.ensure_future(gen.__anext__())
    views.prices["NVDA"] = 120.0
    for _ in range(10):
        clock.advance(TICKER_CHECK_S)
        await clock.settle()
    assert not nxt.done()
    await engine.bus.publish("alert", {"n": 1})
    f = await asyncio.wait_for(nxt, 2)
    assert f.event == "alert"
    await gen.aclose()


async def test_disconnected_client_ends_stream(engine: Engine) -> None:
    clock = engine.clock
    assert isinstance(clock, FakeClock)
    gone = False

    async def is_disconnected() -> bool:
        return gone

    gen = stream_frames(engine.bus, _views(engine), clock, is_disconnected=is_disconnected)
    await gen.__anext__()
    await gen.__anext__()  # snapshot
    nxt = asyncio.ensure_future(gen.__anext__())
    await clock.settle()  # the generator is now waiting on the bus with a 5 s check timer
    gone = True
    clock.advance(TICKER_CHECK_S)
    await clock.settle()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(nxt, 2)
    assert engine.bus.subscribers == 0


# ---------------------------------------------------------------- helpers
def _views(engine: Engine) -> Any:
    from newsengine.api.views import Views

    return Views(engine)


async def _collect(gen: AsyncIterator[Frame]) -> list[Frame]:
    return [f async for f in gen]


@pytest.mark.parametrize("disconnected", [True, False])
async def test_broken_stream_resource_only_silenced_after_disconnect(
    engine: Engine, disconnected: bool
) -> None:
    import anyio

    app = create_app(engine.settings, engine=engine)

    async def producer(scope: Any, receive: Any, send: Any) -> None:
        await receive()
        raise ExceptionGroup("SSE producer", [anyio.BrokenResourceError()])

    async def receive() -> dict[str, str]:
        return {"type": "http.disconnect" if disconnected else "http.request"}

    async def send(message: Any) -> None:
        pass

    app.router = producer
    headers = [(b"host", b"localhost")]
    scope = {"type": "http", "path": "/stream", "method": "GET", "headers": headers}
    if disconnected:
        await app(scope, receive, send)
    else:
        with pytest.raises(ExceptionGroup, match="SSE producer"):
            await app(scope, receive, send)


async def test_filtered_stream_can_resume_from_hello_before_first_match(engine: Engine) -> None:
    await _publish_n(engine.bus, 2)
    frames = stream_frames(engine.bus, _views(engine), engine.clock, types=frozenset({"alert"}))
    hello = await anext(frames)
    await frames.aclose()
    assert hello.id == "2" and hello.retry == 3000 and hello.data is None
    await _publish_n(engine.bus, 1)
    events = await _events(engine, "/stream?types=alert&limit=1", {"Last-Event-ID": hello.id})
    assert [e.id for e in events] == ["3"]


async def test_limit_ignored_by_default_app(engine: Engine) -> None:
    from fastapi import Request

    from newsengine.api.stream import StreamParams

    app = create_app(engine.settings, engine=engine)
    request = Request({"type": "http", "app": app, "query_string": b"limit=1"})
    params = StreamParams(request, limit=1)
    assert params.limit is None
