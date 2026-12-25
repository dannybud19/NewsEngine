"""REST endpoints (ARCH 13; ``/stream`` lives in ``api/stream.py``) [D-04, D-15, O-32, O-38].

| Method and path      | Returns                                                         |
|----------------------|-----------------------------------------------------------------|
| ``GET /healthz``     | 200 while the heartbeat beats and the supervisor is alive; 503  |
|                      | otherwise. Provider trouble never makes it 503                  |
| ``GET /health``      | ``HealthStatus``: providers, quota, network gate, freshness...  |
| ``GET /state``       | every watched ticker with ``as_of``/``stale`` and its reference |
| ``GET /tickers``     | same as ``/state``                                              |
| ``GET /tickers/{s}`` | price, session label, top stories, why-line, last alert; 404    |
| ``GET /tickers/{s}/prices`` | the engine's own price line, up to 72 h; ``since``; 404     |
| ``GET /stories``     | ``Store.stories()``: scored stories, alerted or not             |
| ``GET /alerts``      | ``Store.alerts(tiers=...)``; ``tier`` may repeat; ``after_seq``  |
|                      | is the same cursor as the stream                                |
| ``GET /digest``      | digest rows since ``since``, built on demand, never Claude      |
| ``GET /digests/latest`` | the last delivered digest; 404 when none yet                 |

``since`` without a time zone is read as UTC; a date outside 1970 to 2100 answers 422.
``/events`` lists the latest bus events (seq order), the same feed P8b streams over SSE.
Reads never call a provider (D-04).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AfterValidator

from newsengine.alerts.presentation import present_direction
from newsengine.api.schemas import (
    AlertPage,
    AlertView,
    DigestView,
    HealthStatus,
    PriceHistory,
    StoryPage,
    TickerDetail,
    TickerView,
)
from newsengine.api.views import Views
from newsengine.models import BusEvent, Digest, Tier

router = APIRouter()

MAX_LIMIT = 1000
EARLIEST, LATEST = datetime(1970, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)


def _utc(t: datetime) -> datetime:
    """Every stored time is aware, and views subtract days from ``since``: a naive value or
    one at the edge of the calendar would fail inside the store."""
    t = t.replace(tzinfo=UTC) if t.utcoffset() is None else t
    if not EARLIEST <= t <= LATEST:
        raise ValueError("date must be between 1970 and 2100")
    return t.astimezone(UTC)


Since = Annotated[datetime, AfterValidator(_utc)]


def _views(request: Request) -> Views:
    views: Views | None = getattr(request.app.state, "views", None)
    if views is None:
        raise HTTPException(status_code=503, detail="engine not ready")
    return views


@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    views: Views | None = getattr(request.app.state, "views", None)
    ok = views is not None and views.engine.alive()
    return JSONResponse({"ok": ok}, status_code=200 if ok else 503)


@router.get("/health", response_model=HealthStatus)
async def health(request: Request) -> dict[str, Any]:
    return await _views(request).engine.health()


@router.get("/state", response_model=list[TickerView])
async def state(request: Request) -> list[TickerView]:
    return await _views(request).state()


@router.get("/tickers", response_model=list[TickerView])
async def tickers(request: Request) -> list[TickerView]:
    return await _views(request).state()


@router.get("/tickers/{symbol}", response_model=TickerDetail)
async def ticker_detail(request: Request, symbol: str) -> TickerDetail:
    detail = await _views(request).ticker_detail(symbol)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"unknown symbol {symbol!r}")
    return detail


@router.get("/tickers/{symbol}/prices", response_model=PriceHistory)
async def ticker_prices(request: Request, symbol: str, since: Since | None = None) -> PriceHistory:
    history = _views(request).price_history(symbol, since)
    if history is None:
        raise HTTPException(status_code=404, detail=f"unknown symbol {symbol!r}")
    return history


@router.get("/stories", response_model=StoryPage)
async def stories(
    request: Request,
    ticker: str | None = None,
    since: Since | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100,
) -> StoryPage:
    items = await _views(request).stories(ticker.upper() if ticker else None, since, limit)
    return StoryPage(items=items, count=len(items))


@router.get("/alerts", response_model=AlertPage)
async def alerts(
    request: Request,
    since: Since | None = None,
    symbol: str | None = None,
    tier: Annotated[list[str] | None, Query()] = None,
    after_seq: int | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100,
) -> AlertPage:
    store = _views(request).store
    try:  # ``?tier=digest`` or ``?tier=DIGEST``, may repeat [O-38]
        tiers = [Tier(t.strip().lower()) for t in tier] if tier else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"unknown tier: {exc}") from exc
    rows = await store.alerts(
        since=since,
        symbol=symbol,
        after_seq=after_seq,
        limit=limit,
        tiers=tiers,
    )
    seqs = [a.seq for a in rows if a.seq is not None]
    nxt = max(seqs) if seqs and len(rows) >= limit else None
    return AlertPage(
        items=[AlertView.of(present_direction(r)) for r in rows],
        count=len(rows),
        next_after_seq=nxt,
    )


@router.get("/digest", response_model=DigestView)
async def digest(request: Request, since: Since | None = None) -> DigestView:
    return await _views(request).digest(since)


@router.get("/digests/latest", response_model=Digest)
async def latest_digest(request: Request) -> Digest:
    d = await _views(request).store.latest_digest()
    if d is None:
        raise HTTPException(status_code=404, detail="no digest delivered yet")
    return _views(request).engine.digest_builder.render(d)


@router.get("/events", response_model=list[BusEvent])
async def events(
    request: Request,
    after_seq: int = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100,
) -> list[BusEvent]:
    """Bus events after ``after_seq`` (oldest first). An empty list with ``resync`` semantics
    is never returned silently: a gap answers 410 so the client fetches ``/digest``."""
    bus = _views(request).engine.bus
    found = await bus.since(after_seq)
    if found is None:
        raise HTTPException(status_code=410, detail="events before this seq are gone; resync")
    return found[:limit]
