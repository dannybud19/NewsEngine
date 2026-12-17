# 09. Output API, live stream, replay testing

Research topic 09 for NewsEngine. Covers D-14 (record everything, replay recorded days to tune triggers), D-15 (local FastAPI API with a live event stream plus a terminal feed), and touches D-02 (never a blank screen), D-10 (digest), D-17 (quiet hours), D-23 (build against recorded data).

Researched 17 Dec 2026.

## TL;DR

| Question | Recommendation |
|---|---|
| Push transport | **SSE**, not WebSocket. Traffic is one way (engine to UI), SSE has built-in reconnect and `Last-Event-ID` resume |
| SSE library | **FastAPI native SSE** (`fastapi.sse.EventSourceResponse`, added in 0.135.0). Keep `sse-starlette` (4.0.1, 15 Dec 2026) as the fallback only if we need its shutdown grace or send timeout |
| Resume | Every stream event gets a monotonic integer `id`. Server keeps a ring buffer plus the stored event log; on reconnect replays everything after `Last-Event-ID`. If the gap is too old, send one `resync` event and the client calls `GET /digest?since=` |
| In-process bus | Small custom pub/sub: one bounded `asyncio.Queue` per subscriber, publisher never blocks, a slow subscriber is dropped and reconnects via `Last-Event-ID` |
| Terminal feed | Separate process that is just another SSE client (same path the notch UI will use). Render with **rich** (`Console.print` per event, optional `Live` table). Textual is overkill until there is interaction |
| Time | A `Clock` protocol injected everywhere (`RealClock`, `SimClock`). No `datetime.now()` in core code, enforced by a lint ban |
| Replay | Record raw provider responses to daily JSONL. `ReplayProvider` serves them by sim time. A discrete-event `SimClock` runs a whole day in seconds through the real pipeline |
| Tuning | `newsengine replay --sweep` runs a grid of thresholds over N recorded days and prints a table: alerts/day, precision, recall, median lead time vs a hand-labelled `labels.yaml` |
| Tests | pytest + pytest-asyncio 1.5 (`asyncio_mode = "auto"`), httpx `AsyncClient` + `ASGITransport` for REST, respx for provider mocks, hypothesis for trigger properties and a stateful test of the resume buffer, golden-file test for replay determinism |

## 1. SSE vs WebSocket

| Criterion | SSE | WebSocket |
|---|---|---|
| Direction | Server to client only (all we need) | Both ways |
| Reconnect | Built in: client retries after `retry` ms and sends `Last-Event-ID` | Hand-written backoff and resume protocol |
| Protocol | Plain HTTP `text/event-stream`, curl-able | Upgrade handshake, framing |
| Binary | Text only | Text and binary |
| Browser connection cap | About 6 per domain on HTTP/1.1 | No browser cap |
| Debugging | `curl -N localhost:8787/stream` | Needs a WS client |

Why SSE fits here: one local single-user client (later the notch UI, now the terminal feed), push only, tiny volume (tens of alerts a day plus throttled ticker updates). The 6-connection cap is irrelevant for one local user. The UI never needs to send anything over the stream; commands (mute, snooze) can be plain `POST` calls later.

Sources:
- websocket.org comparison: SSE for "unidirectional server-to-client streaming with automatic reconnection", WebSocket needs manual reconnect, ~6 SSE connections per domain on HTTP/1.1, SSE is UTF-8 only. https://websocket.org/comparisons/sse/
- WHATWG HTML spec, SSE section: `retry` sets reconnection time in ms; `id` sets the last event ID which the client sends back as `Last-Event-ID` on reconnect; lines starting with `:` are comments and the spec suggests a comment "every 15 seconds or so" for proxies. https://html.spec.whatwg.org/multipage/server-sent-events.html

Note for the future notch UI (Swift): consuming SSE from Swift needs either a small SSE parser over `URLSession` byte streams or a library. Not researched here; flag for the UI research topic.

## 2. FastAPI native SSE vs sse-starlette

**Status in Dec 2026**

- FastAPI added native SSE in **0.135.0** (release dated 2026-03-01). Import `from fastapi.sse import EventSourceResponse, ServerSentEvent`. Latest FastAPI on the release notes page is 0.168.1 (2026-12-14). https://fastapi.tiangolo.com/tutorial/server-sent-events/ and https://fastapi.tiangolo.com/release-notes/
- Native features (from the tutorial): `yield` items from a path operation with `response_class=EventSourceResponse`; typed `-> AsyncIterable[Model]` gets Pydantic validation and serialisation; `ServerSentEvent(data=..., event=..., id=..., retry=..., comment=...)`; `raw_data` for non-JSON text; a `ping` comment every 15 s when idle; `Cache-Control: no-cache` and `X-Accel-Buffering: no` set automatically; `Last-Event-ID` read as a normal `Header()` parameter. Reference: https://fastapi.tiangolo.com/reference/sse/
- **sse-starlette** latest is **4.0.1 (15 Dec 2026)**. https://simple-repository.app.cern.ch/project/sse-starlette . Extra features over native: `send_timeout` (detect hung sends), `shutdown_event` + `shutdown_grace_period` (send a farewell event on shutdown), `cleanup_timeout`, `ping_message_factory`. Its README does not cover `Last-Event-ID` (you implement it yourself either way). https://raw.githubusercontent.com/sysid/sse-starlette/main/README.md

**Recommendation:** native FastAPI SSE. One less dependency, typed events show up in OpenAPI, and keep-alive and anti-buffering headers come for free. The only gap that matters to us is a farewell event on shutdown; the client handles a dropped stream anyway, so we do not need it. Pin `fastapi>=0.135`.

## 3. Reconnection and replay of missed events

Rules:

1. Every stream event has `id` = a global monotonic integer `seq` assigned by the `EventLog` when the event is created (not when sent). Persist the counter with the event (stand-in DB now, Mongo later per D-11) so ids survive restarts.
2. Server sends `retry: 3000` on the first event so clients reconnect after 3 s.
3. `EventLog` keeps the last 1,000 events in memory (deque) and everything in storage.
4. On connect with `Last-Event-ID: N`:
   - **Subscribe first, then backfill** (avoids losing events published between the backlog read and the subscribe). Register the subscriber queue, read backlog `seq > N`, send it, then drain the live queue skipping any `seq <= last_sent`.
   - If `N` is older than the buffer and storage (or ids went backwards because of a wipe), send one `event: resync` with `{"reason": "gap", "since": <ts>}`. The client then calls `GET /digest?since=<ts>` (D-10). Never a blank screen (D-02).
5. On connect with no header: send a `snapshot` event (current `/tickers` payload) so a fresh client can draw immediately, then live events.
6. Heartbeats: rely on FastAPI's 15 s `ping` comment. Comments do not change the last event id (per spec only `id` lines do), so they are safe.

What goes on the stream (keep it small; the stream is for attention, not raw data):

| `event` | When | Payload |
|---|---|---|
| `snapshot` | On fresh connect | `TickersSnapshot` |
| `ticker` | Price changed by more than a small step (e.g. 0.25%), throttled to 1 per symbol per 30 s | `TickerUpdate` |
| `alert` | Trigger fired and summary ready | `Alert` |
| `alert_deferred` | Trigger fired during quiet hours (D-17) | `Alert` with `deferred=true` |
| `digest` | Catch-up digest built after wake (D-10) | `Digest` |
| `status` | Provider failover, staleness flips | `HealthStatus` |
| `resync` | Gap too old to replay | `{reason, since}` |

## 4. Endpoint design

Bind to `127.0.0.1` only. Port from config (e.g. 8787). No auth for localhost MVP; add a bearer token from env before any cloud move (D-09).

| Method and path | Returns | Notes |
|---|---|---|
| `GET /health` | `HealthStatus` | Per provider: last success, failover state, staleness. 200 even when degraded (`status: "degraded"`), so availability is visible not hidden |
| `GET /tickers` | `list[TickerView]` | All watched symbols. Always served from cache (D-04, never triggers a provider call) |
| `GET /tickers/{sym}` | `TickerDetail` | Price, change %, session (`regular`/`pre`/`post`, D-16), top 3 stories, current why-line, `as_of`, `stale` |
| `GET /events?since=&limit=&type=&symbol=` | `Page[Event]` | Raw scored news/price events (including ones that did not alert). Useful for debugging thresholds |
| `GET /alerts?since=&limit=&symbol=` | `Page[Alert]` | Only what passed the bar |
| `GET /digest?since=` | `Digest` | "While you were away": top N alerts + deferred items since `since` (default: last stream disconnect or last digest read) |
| `GET /stream` | SSE | Header `Last-Event-ID` optional; query `types=alert,ticker` filter optional |

Pagination: cursor on `seq` (`?after_seq=`) rather than offset, same key as the stream id, so REST and stream agree.

### Pydantic response models (sketch)

```python
# newsengine/api/schemas.py
from datetime import datetime
from typing import Literal, Generic, TypeVar
from pydantic import BaseModel, Field, HttpUrl

Session = Literal["regular", "pre", "post", "closed"]

class Story(BaseModel):
    id: str
    title: str
    source: str
    url: HttpUrl
    published_at: datetime
    category: str | None = None        # earnings, ceo_exit, lawsuit, mna, gov_action...
    outlet_count: int = 1              # D-07 pickup breadth

class TickerView(BaseModel):
    symbol: str
    price: float | None
    change_pct: float | None
    session: Session
    as_of: datetime | None
    stale: bool                        # D-02: show it, but say it is old

class TickerDetail(TickerView):
    why: str | None = None             # one-line reason, from the latest alert
    top_stories: list[Story] = Field(default_factory=list, max_length=5)
    last_alert_seq: int | None = None

class Alert(BaseModel):
    seq: int
    symbol: str
    ts: datetime                       # sim or real clock time, never wall time in replay
    kind: Literal["price_only", "news_only", "news_and_move", "early_move"]
    move_pct: float
    session: Session
    why: str
    stories: list[Story]
    score: float
    deferred: bool = False             # quiet hours (D-17)

class Digest(BaseModel):
    since: datetime
    until: datetime
    items: list[Alert]
    tickers: list[TickerView]

class ProviderStatus(BaseModel):
    name: str
    kind: Literal["price", "news"]
    active: bool
    last_ok: datetime | None
    consecutive_failures: int

class HealthStatus(BaseModel):
    status: Literal["ok", "degraded", "down"]
    clock: Literal["real", "sim"]
    now: datetime
    providers: list[ProviderStatus]
    last_seq: int

T = TypeVar("T")
class Page(BaseModel, Generic[T]):
    items: list[T]
    next_after_seq: int | None
```

## 5. In-process event bus

Requirements: many subscribers (SSE clients, terminal feed, recorder of outputs), publisher is the pipeline and must never block (D-02), deterministic in replay.

```python
# newsengine/bus.py
import asyncio
from collections import deque
from dataclasses import dataclass

@dataclass(frozen=True)
class BusEvent:
    seq: int
    type: str
    payload: dict           # model_dump(mode="json") of a schema model

class Subscriber:
    def __init__(self, maxsize: int = 256):
        self.queue: asyncio.Queue[BusEvent] = asyncio.Queue(maxsize)
        self.lagged = False

class EventBus:
    def __init__(self, store, buffer: int = 1000):
        self._subs: set[Subscriber] = set()
        self._recent: deque[BusEvent] = deque(maxlen=buffer)
        self._store = store                 # persistent EventLog (stand-in DB / Mongo)
        self._seq = store.last_seq()

    async def publish(self, type_: str, payload: dict) -> BusEvent:
        self._seq += 1
        ev = BusEvent(self._seq, type_, payload)
        await self._store.append(ev)        # durable first, so resume can always find it
        self._recent.append(ev)
        for sub in list(self._subs):
            try:
                sub.queue.put_nowait(ev)
            except asyncio.QueueFull:
                sub.lagged = True            # drop the slow client; it reconnects with Last-Event-ID
                self._subs.discard(sub)
        return ev

    def subscribe(self) -> Subscriber:
        sub = Subscriber()
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        self._subs.discard(sub)

    async def since(self, seq: int) -> list[BusEvent] | None:
        """Events with seq > given; None if the gap cannot be filled."""
        if self._recent and seq >= self._recent[0].seq - 1:
            return [e for e in self._recent if e.seq > seq]
        return await self._store.since(seq)  # may return None if pruned
```

Why not a library: the needs are ~60 lines, and libraries like `broadcaster` add Redis/Postgres backends we do not need. If the engine and API ever split into two processes (cloud move, D-09), swap the bus for Redis Streams or Mongo change streams behind the same interface.

### SSE endpoint using the bus

```python
# newsengine/api/stream.py
from typing import Annotated, AsyncIterable
from fastapi import APIRouter, Header, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent

router = APIRouter()

@router.get("/stream", response_class=EventSourceResponse)
async def stream(
    request: Request,
    last_event_id: Annotated[int | None, Header()] = None,
    limit: int | None = None,                 # test hook: close after N events
) -> AsyncIterable[ServerSentEvent]:
    bus = request.app.state.bus
    sub = bus.subscribe()                      # subscribe BEFORE reading backlog
    sent = 0
    try:
        yield ServerSentEvent(comment="newsengine", retry=3000)
        if last_event_id is None:
            snap = request.app.state.views.snapshot()
            yield ServerSentEvent(data=snap, event="snapshot")
            last = bus.last_seq
        else:
            backlog = await bus.since(last_event_id)
            if backlog is None:
                yield ServerSentEvent(data={"reason": "gap"}, event="resync")
                last = bus.last_seq
            else:
                for ev in backlog:
                    yield ServerSentEvent(data=ev.payload, event=ev.type, id=str(ev.seq))
                    sent += 1
                last = backlog[-1].seq if backlog else last_event_id
        while limit is None or sent < limit:
            ev = await sub.queue.get()
            if ev.seq <= last:
                continue                       # already sent from backlog
            yield ServerSentEvent(data=ev.payload, event=ev.type, id=str(ev.seq))
            last, sent = ev.seq, sent + 1
    finally:
        bus.unsubscribe(sub)
```

If a subscriber is dropped for lag, its `queue.get()` simply stops receiving. Add a check: if `sub.lagged`, end the generator so the client reconnects and backfills.

## 6. Terminal feed

Make it a **client of `/stream`**, not a second consumer inside the engine. It then exercises exactly the path the notch UI will use, and it can run in a separate terminal tab.

- Client: `httpx` + `httpx-sse` (`aconnect_sse`, `aiter_sse`; event has `id`, `event`, `data`, `retry`, `.json()`). httpx-sse has **no built-in reconnect**; its README shows a retry loop that tracks the last `id` and `retry` and resends `Last-Event-ID`. https://github.com/florimondmanca/httpx-sse
- Render: **rich**. One coloured line per alert, a compact table on `snapshot`. Textual (workers via `@work`, `run_worker`, `call_from_thread`) is the upgrade path if we later want an interactive TUI. https://textual.textualize.io/guide/workers/

```python
# newsengine/feed/__main__.py
import asyncio, httpx
from httpx_sse import aconnect_sse
from rich.console import Console

console = Console()

async def run(url: str = "http://127.0.0.1:8787/stream") -> None:
    last_id: str | None = None
    delay = 3.0
    async with httpx.AsyncClient(timeout=None) as client:
        while True:
            headers = {"Last-Event-ID": last_id} if last_id else {}
            try:
                async with aconnect_sse(client, "GET", url, headers=headers) as es:
                    async for sse in es.aiter_sse():
                        if sse.id:
                            last_id = sse.id
                        if sse.retry:
                            delay = sse.retry / 1000
                        render(sse.event, sse.json() if sse.data else None)
            except (httpx.HTTPError, httpx.StreamError) as exc:
                console.print(f"[dim]stream lost ({exc.__class__.__name__}), retry in {delay:.0f}s[/]")
            await asyncio.sleep(delay)

def render(event: str, d: dict | None) -> None:
    if event == "alert":
        colour = "green" if d["move_pct"] > 0 else "red"
        tag = " [yellow]EXT[/]" if d["session"] != "regular" else ""
        console.print(f"[bold {colour}]{d['symbol']:<5} {d['move_pct']:+.1f}%[/]{tag}  {d['why']}")
    elif event == "status":
        console.print(f"[dim]status: {d['status']}[/]")
    elif event == "resync":
        console.print("[yellow]missed too much, fetching digest[/]")   # then GET /digest
```

## 7. Replay harness (D-14)

### 7.1 Recording

Record at the **provider boundary**: the raw HTTP response (or WebSocket message) before parsing. Then a parser bug fix can be re-run against old days.

- Hook: wrap each provider's `httpx.AsyncClient` with a response event hook, or a thin transport wrapper, that appends one line per response.
- Files: `data/recordings/YYYY-MM-DD/<provider>.jsonl` (UTC date), gzip when the day closes.
- Strip secrets: remove `token`, `apikey`, `api_key` query params and auth headers before writing (D-09).
- Record failures too (timeouts, 429, 5xx) so failover logic can be replayed.

```json
{"ts": "2026-12-17T14:31:02.418Z", "provider": "finnhub", "kind": "quote",
 "req": {"method": "GET", "url": "https://finnhub.io/api/v1/quote", "params": {"symbol": "NVDA"}},
 "status": 200, "latency_ms": 143, "body": {"c": 182.4, "pc": 176.1, "t": 1797517862}}
```

`ts` = receive time on our side (what the engine saw). Provider timestamps stay inside `body`.

### 7.2 Clock abstraction

Patching time with freezegun or time-machine is the wrong tool for a long-running async pipeline. time-machine is faster and patches stdlib functions everywhere, freezegun rewrites module references and is O(n) in loaded modules (https://time-machine.readthedocs.io/en/stable/comparison.html), but neither drives `asyncio.sleep` scheduling for a whole simulated day. looptime fakes asyncio loop time so sleeps and timeouts take almost no real time (https://looptime.readthedocs.io/introduction/), which is good for unit tests of timers, but the replay driver should not depend on loop internals. So: **inject a clock**.

```python
# newsengine/clock.py
from datetime import datetime, timezone
from typing import Protocol
import asyncio, heapq, itertools

class Clock(Protocol):
    def now(self) -> datetime: ...
    async def sleep_until(self, t: datetime) -> None: ...

class RealClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)
    async def sleep_until(self, t: datetime) -> None:
        await asyncio.sleep(max(0.0, (t - self.now()).total_seconds()))

class SimClock:
    """Discrete-event clock: time jumps to the next waiter as soon as all tasks are idle."""
    def __init__(self, start: datetime, speed: float | None = None):
        self._now = start
        self._speed = speed                         # None = as fast as possible
        self._waiters: list[tuple[datetime, int, asyncio.Future]] = []
        self._tie = itertools.count()               # stable order for equal times (determinism)

    def now(self) -> datetime:
        return self._now

    async def sleep_until(self, t: datetime) -> None:
        if t <= self._now:
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (t, next(self._tie), fut))
        await fut

    async def run(self, until: datetime) -> None:
        """Driver: advance time while waiters exist."""
        while self._waiters and self._waiters[0][0] <= until:
            await _settle()                           # let every runnable task finish its step
            t, _, fut = heapq.heappop(self._waiters)
            if self._speed:
                await asyncio.sleep((t - self._now).total_seconds() / self._speed)
            self._now = t
            fut.set_result(None)
        self._now = until

async def _settle(rounds: int = 50) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)
```

Lint guard: ban `datetime.now`, `datetime.utcnow`, `time.time` outside `clock.py` using ruff's `flake8-tidy-imports` banned-api rule (TID251) or a simple grep test in CI.

### 7.3 Replay providers

`ReplayProvider` implements the same interface as live providers (`async def quote(sym)`, `async def news(sym, since)`). On each poll it returns the **latest recorded response with `ts <= clock.now()`** for that request key. If the live poll schedule differs from the recorded one, the engine still sees what was knowable at that moment, never the future.

```python
# newsengine/replay/provider.py
import bisect, json
from pathlib import Path

class ReplayProvider:
    def __init__(self, path: Path, clock):
        self.clock = clock
        self._by_key: dict[tuple, list] = {}
        for line in path.open():
            r = json.loads(line)
            key = (r["kind"], r["req"]["params"].get("symbol"))
            self._by_key.setdefault(key, []).append(r)
        for v in self._by_key.values():
            v.sort(key=lambda r: r["ts"])
        self._ts = {k: [r["ts"] for r in v] for k, v in self._by_key.items()}

    def _at(self, key):
        now = self.clock.now().isoformat().replace("+00:00", "Z")
        i = bisect.bisect_right(self._ts.get(key, []), now) - 1
        return None if i < 0 else self._by_key[key][i]

    async def quote(self, symbol: str):
        rec = self._at(("quote", symbol))
        if rec is None or rec["status"] != 200:
            raise ProviderUnavailable(symbol)          # replays failover too
        return parse_quote(rec["body"])               # the SAME parser as live
```

(Timestamps compared as ISO strings only works if all are UTC with the same format; normalise at record time.)

### 7.4 Runner and determinism

```
newsengine replay --day 2026-12-17 [--speed 60] [--config cfg.yaml] [--out runs/<id>/]
newsengine replay --days 2026-12-10..2026-12-17 --sweep sweeps/price.yaml --labels labels.yaml
```

Determinism checklist:

| Source of nondeterminism | Fix |
|---|---|
| Wall clock | `SimClock` only; lint ban |
| Task scheduling order | Single pipeline task per stage, `SimClock` tie counter, sort before emitting when several events share a timestamp |
| Dict/set iteration | Sort by `(ts, symbol, id)` before scoring and output |
| Summariser (Claude, D-13) | In replay use a `CachedSummariser`: key = hash of (symbol, story ids, move bucket); hit returns recorded text, miss returns a template line. Never call the API in replay or tests |
| Embedding dedupe (D-11 vector search) | Same caching by text hash, or a deterministic local fallback (e.g. MinHash) in replay |
| Random | No randomness in core; if needed, seed from config |
| Stored state | Replay runs against a fresh in-memory store each time |

Outputs per run in `runs/<run_id>/`: `alerts.jsonl`, `events.jsonl`, `report.md`, `report.json`, `config.yaml` (copy) and `config_hash`. A test runs the same day twice and asserts byte-identical `alerts.jsonl` (golden file).

### 7.5 Labels and metrics

`labels.yaml` is Danny's hand list of what truly mattered on each recorded day:

```yaml
- date: 2026-12-17
  symbol: NVDA
  start: "2026-12-17T21:05:00Z"      # when it became knowable
  end:   "2026-12-17T22:30:00Z"
  what: "Q4 guidance beat, +6% after hours"
  must_alert: true
- date: 2026-12-17
  symbol: AAPL
  start: "2026-12-17T15:00:00Z"
  end:   "2026-12-17T15:20:00Z"
  what: "rumour, faded"
  must_alert: false                   # explicit negative: alerting here is a false positive
```

Matching rule: an alert matches a label if same symbol and alert `ts` in `[start - 15 min, end + 60 min]`. Multiple alerts on one label count once for recall; extra ones are "duplicates" (shown separately, they are noise).

| Metric | Definition | Target to start |
|---|---|---|
| Alerts per day | Count (and per symbol) | 1 to 5 across 5 stocks |
| Precision | Matched alerts / all alerts (duplicates excluded) | High; this is the "do not distract" goal |
| Recall | `must_alert` labels hit / `must_alert` labels | Near 100%; "never miss what matters" |
| Lead time | Median of first alert ts minus label start | As low as possible |
| Duplicate rate | Repeat alerts on an already-alerted label / alerts | Near 0 |
| Deferred | Alerts moved to digest by quiet hours | Informational |
| False positive list | Unmatched alerts with their why-line | Read by hand to improve labels or rules |

Sweep file and output:

```yaml
# sweeps/price.yaml
grid:
  price_pct: [3.0, 4.0, 5.0]        # D-06 default 4
  early_pct: [1.0, 1.5, 2.0]        # D-08 default 1.5
  min_outlets: [1, 2, 3]            # D-07 pickup breadth
```

```
price  early  outlets | alerts/day  precision  recall  lead(min)  dup
4.0    1.5    2       |    2.6        0.85      1.00     4.0     0.00
3.0    1.5    2       |    4.1        0.62      1.00     3.5     0.05
...
```

Sort by recall first (must not miss), then precision, then alerts/day. Because the pipeline is deterministic, the sweep can run configs in parallel processes.

## 8. Testing strategy

### 8.1 Tooling (versions as of Dec 2026)

| Tool | Use | Notes |
|---|---|---|
| pytest | Runner | |
| pytest-asyncio 1.5.0 (2026-11-12) | Async tests | 1.0 removed the `event_loop` fixture; use `loop_scope` and `asyncio_mode = "auto"`. https://pytest-asyncio.readthedocs.io/en/stable/reference/changelog.html |
| httpx `AsyncClient(transport=ASGITransport(app))` | REST endpoint tests in-process | See stream caveat below |
| respx | Mock provider HTTP | `respx_mock` pytest fixture, `respx_mock.get(url).mock(return_value=httpx.Response(...))`, `side_effect` for timeouts and 429 sequences. Requires HTTPX 0.25+. https://github.com/lundberg/respx |
| hypothesis | Property and stateful tests | `RuleBasedStateMachine` for bus/resume. https://hypothesis.readthedocs.io/en/latest/stateful.html |
| httpx-sse | SSE client in tests and terminal feed | https://github.com/florimondmanca/httpx-sse |
| looptime (optional) | Instant `asyncio.sleep` in timer unit tests | https://pypi.org/project/looptime/ |

### 8.2 Known gotcha: streaming through ASGITransport

httpx's `ASGITransport` does **not stream responses**: an infinite SSE endpoint called through it hangs the test. Issue open since 2022, linked fix PR still open. https://github.com/encode/httpx/issues/2186 and https://github.com/encode/httpx/discussions/1787

Ways around it (use all three at different layers):
1. Unit test the bus and the `stream()` generator logic directly (call the generator, collect N items).
2. The `?limit=N` query param makes the stream finite, so `ASGITransport` returns once N events are sent.
3. One integration test starts real uvicorn on a random free port in a background task and connects with `httpx-sse` over a socket. This also covers real reconnect: kill the connection, reconnect with `Last-Event-ID`, assert no gaps and no duplicates.

Also: `ASGITransport` does not run the app's lifespan startup/shutdown (general httpx behaviour, not re-verified here). Either build state in a fixture and attach to `app.state`, or wrap with `asgi_lifespan.LifespanManager`.

### 8.3 Test pyramid

| Layer | What | Example |
|---|---|---|
| Unit | Parsers per provider on recorded fixtures; trigger rules; scoring; quiet hours; session labelling (D-16) | `parse_quote(fixture) == Quote(...)` |
| Property | Trigger invariants | Raising `price_pct` never increases alert count; alert never fires below `early_pct`; dedupe is idempotent; seq strictly increasing |
| Stateful | Bus + resume | Random publish/connect/disconnect/reconnect sequences; invariant: every client sees every seq exactly once, in order, or gets a `resync` |
| Provider | Failover with respx | Primary returns 500 three times then fallback used; `/health` shows `degraded` |
| API | REST with `ASGITransport` | `/tickers` returns stale cached values when all providers are down (D-02) |
| Replay | Golden day | Replay a tiny recorded fixture day (committed to `tests/fixtures/recordings/`), assert `alerts.jsonl` equals golden; run twice, identical |
| Integration | Real uvicorn + SSE client | Reconnect without loss |

### 8.4 Sketches

```toml
# pyproject.toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
markers = ["integration: starts a real server"]
```

```python
# tests/conftest.py
import pytest, httpx
from httpx import ASGITransport
from newsengine.api.app import create_app
from newsengine.clock import SimClock
from datetime import datetime, timezone

@pytest.fixture
def clock():
    return SimClock(datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc))

@pytest.fixture
async def app(clock):
    return create_app(clock=clock, store="memory", providers="fake")

@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="http://test") as c:
        yield c
```

```python
# tests/api/test_tickers.py
async def test_tickers_served_stale_when_providers_down(client, app):
    app.state.cache.put_quote("NVDA", 182.4, as_of="2026-12-17T14:00:00Z")
    app.state.providers.fail_all()
    r = await client.get("/tickers/NVDA")
    assert r.status_code == 200
    body = r.json()
    assert body["price"] == 182.4 and body["stale"] is True
```

```python
# tests/providers/test_failover.py
import httpx, respx

async def test_falls_back_after_primary_errors(respx_mock, price_service):
    respx_mock.get("https://finnhub.io/api/v1/quote").mock(return_value=httpx.Response(500))
    respx_mock.get(url__startswith="https://www.alphavantage.co/").mock(
        return_value=httpx.Response(200, json=ALPHA_QUOTE_FIXTURE))
    q = await price_service.quote("NVDA")
    assert q.source == "alphavantage"
```

```python
# tests/triggers/test_properties.py
from hypothesis import given, strategies as st

moves = st.lists(st.floats(-15, 15, allow_nan=False), min_size=1, max_size=200)

@given(moves, st.floats(1, 10), st.floats(0.1, 5))
def test_higher_threshold_never_more_alerts(series, t, bump):
    assert len(price_alerts(series, t + bump)) <= len(price_alerts(series, t))
```

```python
# tests/replay/test_golden.py
async def test_replay_is_deterministic(tmp_path):
    a = await run_replay(day="fixture-day", out=tmp_path / "a")
    b = await run_replay(day="fixture-day", out=tmp_path / "b")
    assert (tmp_path / "a/alerts.jsonl").read_bytes() == (tmp_path / "b/alerts.jsonl").read_bytes()
    assert (tmp_path / "a/alerts.jsonl").read_text() == GOLDEN.read_text()
```

```python
# tests/api/test_stream_limit.py  (finite stream works through ASGITransport)
from httpx_sse import aconnect_sse

async def test_resume_from_last_event_id(client, app):
    for i in range(5):
        await app.state.bus.publish("alert", {"n": i})
    async with aconnect_sse(client, "GET", "/stream?limit=2",
                            headers={"Last-Event-ID": "3"}) as es:
        ids = [e.id async for e in es.aiter_sse() if e.id]
    assert ids == ["4", "5"]
```

## 9. Proposed module layout

```
newsengine/
  clock.py                 # Clock, RealClock, SimClock (only place allowed to read wall time)
  bus.py                   # EventBus, Subscriber, BusEvent
  store/                   # EventLog + caches; memory impl now, Mongo later (D-11, D-23)
  providers/
    base.py                # PriceProvider / NewsProvider protocols, ProviderUnavailable
    recorder.py            # httpx hook -> data/recordings/YYYY-MM-DD/<provider>.jsonl
    finnhub.py, ...        # live providers (topic of other research)
  pipeline/                # ingest -> dedupe -> score -> trigger -> summarise -> publish
  api/
    app.py                 # create_app(clock, store, providers); lifespan starts pipeline
    schemas.py             # Pydantic models above
    routes.py              # /health /tickers /events /alerts /digest
    stream.py              # /stream SSE
  feed/
    __main__.py            # python -m newsengine.feed  (rich terminal client)
  replay/
    provider.py            # ReplayProvider
    runner.py              # run one day / range with SimClock
    labels.py              # load labels.yaml, matching
    metrics.py             # precision, recall, lead time, alerts/day
    sweep.py               # grid runner, report.md / report.json
  cli.py                   # newsengine serve | feed | replay | record
tests/
  fixtures/recordings/fixture-day/*.jsonl
  fixtures/golden/alerts.jsonl
  unit/ property/ api/ providers/ replay/ integration/
data/recordings/           # gitignored
runs/                      # gitignored
```

## 10. Risks and open questions

| Risk | Mitigation |
|---|---|
| Recorded files contain API keys | Scrub at write time; unit test that recorder output contains no `token=` |
| Recordings grow large | gzip per day; quotes for 5 symbols at 1/min is small. Revisit with D-12 retention |
| Replay differs from live because live polls at different times than recorded | ReplayProvider returns "latest known at sim time", which matches what live would have seen |
| Labels are subjective and few | Start with 5 to 10 days; track false positives by hand; labels file is versioned in git |
| LLM summary in replay | Cached or templated; trigger metrics do not depend on summary text |
| Native SSE is young (since March 2026) | Thin wrapper in `api/stream.py`; switching to sse-starlette is a one-file change |

## Sources

- FastAPI SSE tutorial: https://fastapi.tiangolo.com/tutorial/server-sent-events/
- FastAPI SSE reference: https://fastapi.tiangolo.com/reference/sse/
- FastAPI release notes: https://fastapi.tiangolo.com/release-notes/
- sse-starlette README: https://raw.githubusercontent.com/sysid/sse-starlette/main/README.md
- sse-starlette versions: https://simple-repository.app.cern.ch/project/sse-starlette
- WHATWG HTML, server-sent events: https://html.spec.whatwg.org/multipage/server-sent-events.html
- SSE vs WebSocket: https://websocket.org/comparisons/sse/
- httpx ASGITransport does not stream: https://github.com/encode/httpx/issues/2186
- SSE test hang discussion: https://github.com/encode/httpx/discussions/1787
- httpx-sse: https://github.com/florimondmanca/httpx-sse
- pytest-asyncio changelog: https://pytest-asyncio.readthedocs.io/en/stable/reference/changelog.html
- respx: https://github.com/lundberg/respx
- time-machine vs freezegun: https://time-machine.readthedocs.io/en/stable/comparison.html
- looptime: https://looptime.readthedocs.io/introduction/
- Textual workers: https://textual.textualize.io/guide/workers/
- Hypothesis stateful testing: https://hypothesis.readthedocs.io/en/latest/stateful.html (page fetch was blocked; API named from general knowledge)
- MDN "Using server-sent events" (fetch blocked; spec used instead): https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events
