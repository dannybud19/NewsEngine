"""``GET /stream``: the live Server-Sent Events feed (ARCH 12) [D-15, O-05, O-29].

Contract
--------
- Every bus event goes out with ``id: <seq>`` (monotonic, never reused, ARCH 12).
- Fresh connect (no ``Last-Event-ID``): one ``snapshot`` event (every ``TickerView``) whose
  id is the bus seq at subscribe time, so a reconnect resumes right after it.
- Resume (``Last-Event-ID: n``): the handler subscribes to the bus BEFORE reading the
  backlog (``bus.since(n)``), sends the backlog, then live events skipping any seq it has
  already sent. Nothing published in between can fall through the crack.
- Gap (``n`` older than the ring buffer and the log, or ahead of the bus after a reset):
  one ``resync`` event, then a fresh ``snapshot``; the client fetches ``GET /digest?since=``.
- ``ticker`` events (no id, live state only): a symbol whose price moved more than 0.25%
  since the last value this client saw, at most one per symbol per 30 s of clock time.
- ``retry: 3000`` on the first frame. Keep-alive ``: ping`` comments every 15 s come from
  FastAPI's built-in SSE support (sse-starlette pings the same way in the fallback).
- ``types=alert,digest`` (comma separated or repeated) filters events; ``resync`` is always
  sent, a client must hear about a gap. In test mode ``limit=N`` closes after N events
  (test hook: ``httpx.ASGITransport`` cannot read an endless stream).
- A subscriber dropped for lagging (queue full) ends its stream; the client reconnects with
  its last id and catches up from the backlog, so a slow client never blocks the engine.

The API binds 127.0.0.1 only (O-05); Docker binds 0.0.0.0 inside the container through
``serve --unsafe-bind`` and compose publishes it on 127.0.0.1 (O-29).

FastAPI >= 0.135 has SSE built in (``fastapi.sse``). If it is missing, the same frames are
sent through ``sse-starlette`` (not a declared dependency; install it only in that case).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from newsengine.bus import EventBus, SubscriberLagged
from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import BusEvent

if TYPE_CHECKING:
    from newsengine.api.views import Views

log = get_logger(__name__)

STREAM_TYPES = frozenset(
    {
        "snapshot",
        "ticker",
        "alert",
        "alert_deferred",
        "alert_updated",
        "digest",
        "status",
        "resync",
    }
)
ALWAYS_SENT = frozenset({"resync"})
RETRY_MS = 3000
TICKER_CHECK_S = 5.0  # clock seconds between checks of the price book for ``ticker`` events
TICKER_MIN_MOVE = 0.0025  # 0.25% since the last value this client saw
TICKER_MIN_GAP_S = 30.0  # at most one ``ticker`` per symbol per 30 s
MAX_LIMIT = 100_000


@dataclass(frozen=True)
class Frame:
    """One SSE frame, independent of the SSE library that writes it."""

    event: str | None = None
    data: Any = None
    id: str | None = None
    retry: int | None = None
    comment: str | None = None


def parse_types(raw: list[str] | None) -> frozenset[str] | None:
    """``?types=alert,digest&types=status`` -> the set; None means every type."""
    if not raw:
        return None
    found = {t.strip() for item in raw for t in item.split(",") if t.strip()}
    unknown = found - STREAM_TYPES
    if unknown:
        raise ValueError(f"unknown event type(s): {', '.join(sorted(unknown))}")
    return frozenset(found) or None


def parse_last_event_id(raw: str | None) -> int | None:
    """The resume point. Missing or blank = fresh connect. Anything that is not a seq
    (garbage, negative) becomes -1, which ``bus.since`` treats as a gap -> resync."""
    if raw is None or not raw.strip():
        return None
    try:
        n = int(raw.strip())
    except ValueError:
        return -1
    return n if n >= 0 else -1


class _TickerWatch:
    """Per-connection memory of the prices this client has seen, for ``ticker`` events."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._seen: dict[str, tuple[float, float]] = {}  # symbol -> (price, mono when sent)

    def baseline(self, views: list[dict[str, Any]]) -> None:
        now = self._clock.mono()
        for v in views:
            if v.get("price") is not None:
                self._seen[v["symbol"]] = (float(v["price"]), now)

    def changed(self, views: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = self._clock.mono()
        out = []
        for v in views:
            price = v.get("price")
            if price is None:
                continue
            prev = self._seen.get(v["symbol"])
            if prev is not None:
                old, sent = prev
                moved = abs(float(price) / old - 1.0) if old else 0.0
                if moved <= TICKER_MIN_MOVE or now - sent < TICKER_MIN_GAP_S:
                    continue
            self._seen[v["symbol"]] = (float(price), now)
            out.append(v)
        return out


async def _ticker_views(views: Views) -> list[dict[str, Any]]:
    return [v.model_dump(mode="json") for v in await views.state()]


async def _snapshot(views: Views, clock: Clock, seq: int) -> dict[str, Any]:
    return {
        "seq": seq,
        "as_of": clock.now().isoformat(),
        "tickers": await _ticker_views(views),
    }


def _bus_frame(ev: BusEvent) -> Frame:
    return Frame(event=ev.type, data=ev.payload, id=str(ev.seq))


async def stream_frames(
    bus: EventBus,
    views: Views,
    clock: Clock,
    *,
    last_event_id: int | None = None,
    types: frozenset[str] | None = None,
    limit: int | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[Frame]:
    """The whole stream contract as plain frames (unit-testable without HTTP)."""
    sub = bus.subscribe()  # BEFORE reading the backlog: nothing can fall in between
    start = sub.last_seq
    sent = 0
    watch = _TickerWatch(clock)

    def wanted(name: str) -> bool:
        return types is None or name in types or name in ALWAYS_SENT

    def done() -> bool:
        return limit is not None and sent >= limit

    try:
        # A filtered client may disconnect before its first matching event. Never
        # advance the resume point on a reconnect until its backlog has been sent.
        resume = str(start) if last_event_id is None and not wanted("snapshot") else None
        yield Frame(comment="newsengine stream", retry=RETRY_MS, id=resume)
        last = start
        backlog: list[BusEvent] | None = []
        if last_event_id is not None:
            backlog = await bus.since(last_event_id)
        if last_event_id is None or backlog is None:
            if backlog is None:
                log.info("stream.resync", last_event_id=last_event_id, bus_seq=start)
                sent += 1
                yield Frame(
                    event="resync",
                    data={
                        "reason": "gap",
                        "last_event_id": last_event_id,
                        "seq": start,
                        "since": None,  # the client knows when it last heard from us
                    },
                    id=str(start),
                )
                if done():
                    return
            snap = await _snapshot(views, clock, start)
            watch.baseline(snap["tickers"])
            if wanted("snapshot"):
                sent += 1
                yield Frame(event="snapshot", data=snap, id=str(start))
                if done():
                    return
        else:
            watch.baseline(await _ticker_views(views))
            for old in backlog:
                last = max(last, old.seq)
                if wanted(old.type):
                    sent += 1
                    yield _bus_frame(old)
                    if done():
                        return
            # events published between subscribe() and since() may sit in the queue too:
            # never send anything at or below what the client already has
            last = max(last, last_event_id)
        next_check = clock.mono() + TICKER_CHECK_S
        while not done():
            ev: BusEvent | None = None
            try:
                wait = max(0.0, next_check - clock.mono())
                ev = await clock.wait_for(sub.get(), wait)
            except TimeoutError:
                pass
            except SubscriberLagged:
                if sub.lagged:  # else the server is stopping
                    log.info("stream.lagged", last_seq=last)
                return  # the client reconnects with its last id and catches up
            if ev is not None and ev.seq > last:
                last = ev.seq
                if wanted(ev.type):
                    sent += 1
                    yield _bus_frame(ev)
                    if done():
                        return
            if clock.mono() >= next_check:
                next_check = clock.mono() + TICKER_CHECK_S
                if is_disconnected is not None and await is_disconnected():
                    return
                if wanted("ticker"):
                    for v in watch.changed(await _ticker_views(views)):
                        sent += 1
                        yield Frame(event="ticker", data=v)
                        if done():
                            return
    finally:
        bus.unsubscribe(sub)


# ---------------------------------------------------------------- HTTP endpoint
router = APIRouter()


class StreamParams:
    """Request checks run as a dependency, so a bad request is a plain 4xx/503 answered
    before any SSE byte is sent."""

    def __init__(
        self,
        request: Request,
        last_event_id: Annotated[str | None, Header()] = None,
        types: Annotated[list[str] | None, Query()] = None,
        limit: Annotated[int | None, Query(ge=1, le=MAX_LIMIT)] = None,
    ) -> None:
        views: Views | None = getattr(request.app.state, "views", None)
        if views is None:
            raise HTTPException(status_code=503, detail="engine not ready")
        try:
            self.types = parse_types(types)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        self.views = views
        self.last_event_id = parse_last_event_id(last_event_id)
        self.limit = limit if request.app.state.test_mode else None
        self.is_disconnected = request.is_disconnected

    def frames(self) -> AsyncIterator[Frame]:
        engine = self.views.engine
        return stream_frames(
            engine.bus,
            self.views,
            engine.clock,
            last_event_id=self.last_event_id,
            types=self.types,
            limit=self.limit,
            is_disconnected=self.is_disconnected,
        )


try:
    from fastapi.sse import EventSourceResponse, ServerSentEvent

    NATIVE_SSE = True
except ImportError:  # pragma: no cover (FastAPI >= 0.135 is pinned; fallback only)
    NATIVE_SSE = False


if NATIVE_SSE:

    @router.get("/stream", response_class=EventSourceResponse)
    async def stream(
        params: Annotated[StreamParams, Depends()],
    ) -> AsyncIterator[ServerSentEvent]:
        async for f in params.frames():
            yield ServerSentEvent(
                data=f.data, event=f.event, id=f.id, retry=f.retry, comment=f.comment
            )

else:  # pragma: no cover (exercised only where FastAPI lacks fastapi.sse)
    import importlib
    import json

    async def _stream_fallback(params: Annotated[StreamParams, Depends()]) -> Any:
        sse = importlib.import_module("sse_starlette")

        async def gen() -> AsyncIterator[Any]:
            async for f in params.frames():
                data = None if f.data is None else json.dumps(f.data)
                yield sse.ServerSentEvent(
                    data=data, event=f.event, id=f.id, retry=f.retry, comment=f.comment
                )

        return sse.EventSourceResponse(gen(), ping=15)

    router.add_api_route("/stream", _stream_fallback, methods=["GET"])
