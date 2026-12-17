"""The one httpx client factory every HTTP adapter uses (ARCH 7.1, 7.4) [D-14, O-32, O-45].

- Timeouts ``Timeout(10, connect=5)``.
- A neutral ``User-Agent`` (EDGAR passes its declared one through ``user_agent``; the recorder
  writes every User-Agent as ``NewsEngine <redacted>``).
- With a :class:`Recorder`, every response is written by the event hook and every transport
  exception (timeout, connect error) by :class:`RecordingTransport`, because httpx response
  hooks do not fire on exceptions. Failures must be recorded so failover replays.
- ``transport`` is injectable: a ``ReplayTransport`` for replay, or a respx mock in tests.
"""

from __future__ import annotations

import httpx

from newsengine.config import Settings
from newsengine.recording.recorder import Recorder

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
DEFAULT_USER_AGENT = "NewsEngine/0.1"


class RecordingTransport(httpx.AsyncBaseTransport):
    """Wraps a transport and records requests that fail before a response exists."""

    def __init__(self, inner: httpx.AsyncBaseTransport, recorder: Recorder) -> None:
        self.inner = inner
        self.recorder = recorder

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self.inner.handle_async_request(request)
        except Exception as exc:
            self.recorder.record_exception(request, exc)
            raise

    async def aclose(self) -> None:
        await self.inner.aclose()


def make_client(
    name: str,
    settings: Settings | None = None,
    recorder: Recorder | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    user_agent: str | None = None,
    timeout: httpx.Timeout = DEFAULT_TIMEOUT,
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for provider ``name``. ``settings`` is accepted so callers
    hand over one object; only ``app.record`` is read (False turns the recorder off)."""
    if settings is not None and not settings.app.record:
        recorder = None
    inner: httpx.AsyncBaseTransport = transport or httpx.AsyncHTTPTransport()
    hooks = {}
    if recorder is not None:
        inner = RecordingTransport(inner, recorder)
        hooks = recorder.event_hooks()
    return httpx.AsyncClient(
        transport=inner,
        timeout=timeout,
        headers={"User-Agent": user_agent or DEFAULT_USER_AGENT},
        event_hooks=hooks,
    )
