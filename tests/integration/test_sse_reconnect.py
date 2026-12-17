"""Real uvicorn on 127.0.0.1, real sockets, real reconnects (P8b, ARCH 12) [O-05].

``httpx.ASGITransport`` cannot stream an endless response, so this is the one place the
stream runs as it does on the laptop: a uvicorn server on a free loopback port, an
httpx-sse client that drops the connection mid-stream (and once sees the whole server
stopped and restarted) and resumes with ``Last-Event-ID``. Every seq must arrive exactly
once, in order. Run by ``make test-integration`` (sockets limited to 127.0.0.1).
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from httpx_sse import aconnect_sse

from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.engine.pipeline import Engine
from tests.fakes.market import FakeMarket, et, make_engine

pytestmark = pytest.mark.integration

TOTAL = 60


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


class LiveServer:
    def __init__(self, engine: Engine, port: int) -> None:
        self.app = create_app(engine.settings, engine=engine)
        self.port = port
        self.server: uvicorn.Server | None = None
        self.task: asyncio.Task[Any] | None = None

    async def start(self) -> None:
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            lifespan="off",
            timeout_graceful_shutdown=1,
        )
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve())
        for _ in range(500):
            if self.server.started:
                return
            if self.task.done():
                self.task.result()
            await asyncio.sleep(0.01)
        raise AssertionError("uvicorn did not start")

    async def stop(self) -> None:
        assert self.server is not None and self.task is not None
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 10)


@pytest.fixture
def engine() -> Iterator[Engine]:
    clock = FakeClock(et(2026, 12, 16, 10, 0))
    eng = make_engine(clock, FakeMarket(clock))
    yield eng
    eng.localdb.close()


async def _publisher(engine: Engine, n: int, start: int, pause: float = 0.004) -> None:
    for i in range(start, start + n):
        await engine.bus.publish("alert" if i % 3 else "status", {"n": i})
        await asyncio.sleep(pause)


async def _read(
    client: httpx.AsyncClient,
    url: str,
    last_id: str | None,
    got: list[int],
    max_events: int | None,
) -> str | None:
    """One connection: read until ``max_events`` bus events, then drop it. Returns the last
    id seen (to resend as ``Last-Event-ID``)."""
    headers = {"Last-Event-ID": last_id} if last_id else {}
    n = 0
    async with aconnect_sse(client, "GET", url, headers=headers) as es:
        assert es.response.status_code == 200
        async for sse in es.aiter_sse():
            if sse.id:
                last_id = sse.id
            if not sse.data or sse.event in ("snapshot", "resync"):
                continue
            got.append(int(sse.id))
            n += 1
            if max_events is not None and n >= max_events:
                break  # leaving the context closes the socket mid-stream
            if len(got) >= TOTAL:
                break
    return last_id


async def test_kill_and_reconnect_no_loss_no_dupes(engine: Engine) -> None:
    port = _free_port()
    live = LiveServer(engine, port)
    await live.start()
    url = f"http://127.0.0.1:{port}/stream"
    got: list[int] = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, read=10.0)) as client:
        # fresh connect first (snapshot), so the client has an id before anything is published
        first = asyncio.create_task(_read(client, url, None, got, max_events=7))
        for _ in range(500):
            if engine.bus.subscribers:
                break
            await asyncio.sleep(0.01)
        pub = asyncio.create_task(_publisher(engine, 30, 1))
        last: str | None = await first
        # 1) drop the connection every 7 events while the publisher keeps going
        while len(got) < 20:
            last = await _read(client, url, last, got, max_events=7)
        await pub

        # 2) kill the whole server; events keep being published while it is down
        await live.stop()
        with pytest.raises(httpx.ConnectError):
            await _read(client, url, last, got, max_events=1)
        await _publisher(engine, 15, 31, pause=0)
        live = LiveServer(engine, port)
        await live.start()

        # 3) reconnect with the last id: the backlog fills the gap, then live events follow
        pub = asyncio.create_task(_publisher(engine, TOTAL - 45, 46))
        while len(got) < TOTAL:
            try:
                last = await asyncio.wait_for(_read(client, url, last, got, max_events=None), 10)
            except TimeoutError:
                raise AssertionError(f"stuck: last={last} got={got}") from None
        await pub
    await live.stop()

    assert got == list(range(1, TOTAL + 1))  # every seq exactly once, in order
    assert engine.bus.subscribers == 0  # every dropped connection unsubscribed


async def test_feed_follows_real_server(engine: Engine) -> None:
    """The terminal feed against a real socket: snapshot, then live lines."""
    import io

    from rich.console import Console

    from newsengine.feed import run

    port = _free_port()
    live = LiveServer(engine, port)
    await live.start()
    buf = io.StringIO()
    console = Console(file=buf, width=200, color_system=None)
    task = asyncio.create_task(run(f"http://127.0.0.1:{port}/stream", console, max_events=3))
    for _ in range(500):
        if engine.bus.subscribers:
            break
        await asyncio.sleep(0.01)
    await engine.bus.publish("status", {"kind": "probe", "n": 1})
    await engine.bus.publish("status", {"kind": "probe", "n": 2})
    assert await asyncio.wait_for(task, 10) == 3
    await live.stop()
    out = buf.getvalue()
    assert "connected: 5 tickers" in out
    assert "status: probe n=1" in out and "status: probe n=2" in out
