"""Terminal feed: an SSE client of ``GET /stream`` (ARCH 13.1) [D-15, D-02, O-05].

``python -m newsengine feed`` (or ``python -m newsengine.feed``, ``make feed``) connects to
the local API, prints one line per event and keeps going:

- httpx-sse has no reconnect of its own, so ``run`` loops: it resends the last ``id`` as
  ``Last-Event-ID`` and the server replays what was missed (no gaps, no duplicates);
- the wait between tries starts at the server's ``retry`` (3 s) and doubles to 30 s;
- the server pings every 15 s, so a read timeout of 45 s means the link is dead even when
  no error came back (laptop sleep, Wi-Fi gone);
- on ``resync`` (missed more than the server keeps) it fetches ``GET /digest?since=``;
- the stream being down, or every ticker being stale, prints one loud line (D-02).

The feed is a separate process and a client like the future notch UI, so it may use the
wall clock (it never runs inside the engine).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, tzinfo
from typing import Any

import httpx
from httpx_sse import SSEError, aconnect_sse
from rich.console import Console

from newsengine.feed.render import FeedState, render

DEFAULT_URL = "http://127.0.0.1:8787/stream"
MAX_DELAY_S = 30.0
READ_TIMEOUT_S = 45.0  # 3 missed 15 s pings


def digest_url(stream_url: str) -> str:
    """``http://h:p/stream`` -> ``http://h:p/digest``."""
    base = stream_url.split("?", 1)[0].rstrip("/")
    if base.endswith("/stream"):
        base = base[: -len("/stream")]
    return f"{base}/digest"


async def _fetch_digest(
    client: httpx.AsyncClient, url: str, since: datetime | None
) -> dict[str, Any]:
    params = {"since": since.isoformat()} if since else None
    r = await client.get(digest_url(url), params=params)
    r.raise_for_status()
    body = r.json()
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    return body


async def run(
    url: str = DEFAULT_URL,
    console: Console | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    max_events: int | None = None,
    max_attempts: int | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    tz: tzinfo | None = None,
) -> int:
    """Follow the stream until cancelled (or ``max_events`` / ``max_attempts`` for tests).
    Returns the number of events shown."""
    console = console or Console(highlight=False)
    state = FeedState()
    own = client is None
    client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, read=READ_TIMEOUT_S), headers={"Accept": "text/event-stream"}
    )
    last_id: str | None = None
    last_rx: datetime | None = None
    base_delay = 3.0
    delay = base_delay
    shown = 0
    attempts = 0

    def out(line: str | None) -> None:
        if line:
            console.print(line, highlight=False, soft_wrap=True)

    try:
        while max_attempts is None or attempts < max_attempts:
            attempts += 1
            headers = {"Last-Event-ID": last_id} if last_id is not None else {}
            try:
                async with aconnect_sse(client, "GET", url, headers=headers) as es:
                    es.response.raise_for_status()
                    out(state.connected())
                    delay = base_delay
                    async for sse in es.aiter_sse():
                        if sse.retry:
                            base_delay = delay = sse.retry / 1000
                        if sse.id:
                            last_id = sse.id
                        if not sse.data:
                            continue
                        try:
                            data = sse.json()
                        except ValueError:
                            out("[yellow]skipping stream event with invalid JSON[/]")
                            continue
                        if not isinstance(data, dict):
                            out("[yellow]skipping stream event without a JSON object[/]")
                            continue
                        if sse.event == "resync":
                            out(render(sse.event, data, tz=tz))
                            try:
                                digest = await _fetch_digest(client, url, last_rx)
                                out(render("digest", digest, tz=tz))
                            except (httpx.HTTPError, ValueError) as exc:
                                out(f"[yellow]could not fetch the digest: {exc!r}[/]")
                        else:
                            out(render(sse.event, data, tz=tz))
                            out(state.apply(sse.event, data))
                        last_rx = datetime.now(UTC)
                        shown += 1
                        if max_events is not None and shown >= max_events:
                            return shown
                # the server ended the stream (restart, or we lagged): reconnect quietly
            except (httpx.HTTPError, SSEError) as exc:
                out(state.disconnected(_reason(exc, url), delay))
                await sleep(delay)
                delay = min(delay * 2, MAX_DELAY_S)
                continue
            await sleep(min(delay, base_delay))
        return shown
    finally:
        if own:
            await client.aclose()


def _reason(exc: Exception, url: str) -> str:
    if isinstance(exc, httpx.ConnectError):
        return f"cannot reach {url} (is `make run` or `make demo` going?)"
    if isinstance(exc, httpx.ReadTimeout):
        return f"no data or ping from {url} for {READ_TIMEOUT_S:.0f}s"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{url} answered {exc.response.status_code}"
    return f"{type(exc).__name__} on {url}"


def main(url: str = DEFAULT_URL) -> int:
    console = Console(highlight=False)
    console.print(f"[dim]newsengine feed: following {url} (Ctrl-C to stop)[/]")
    try:
        asyncio.run(run(url, console))
    except KeyboardInterrupt:
        console.print("[dim]bye[/]")
    return 0


__all__ = ["DEFAULT_URL", "digest_url", "main", "render", "run"]
