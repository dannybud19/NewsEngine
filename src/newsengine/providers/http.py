"""httpx client factory and the one request helper every adapter uses (ARCH 7.1, 7.4).

- ``make_client``: ``Timeout(10, connect=5)``, a default ``User-Agent``, the recorder's event
  hooks, and an injectable transport (respx in tests, ``ReplayTransport`` in replay).
- ``fetch``: one request; transport exceptions and non-2xx answers become
  ``reliability.errors`` (``classify_http``), and exceptions are recorded too, because httpx
  response hooks do not fire when no response arrives.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from weakref import WeakKeyDictionary

import httpx

from newsengine.config import Settings
from newsengine.recording.recorder import Recorder
from newsengine.reliability.errors import RateLimited, classify_http

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
DEFAULT_USER_AGENT = "NewsEngine/0.1"
_RECORDERS: WeakKeyDictionary[httpx.AsyncClient, Recorder] = WeakKeyDictionary()


def make_client(
    name: str,
    settings: Settings | None = None,
    recorder: Recorder | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for provider ``name`` (``name`` is for logs and symmetry).

    ``settings`` is accepted so a later phase can read per-provider options; secrets are never
    put on the client here (adapters add their own auth headers per request).
    """
    del settings  # reserved (per-provider timeouts later); keeps one signature for P3 and P4
    hooks = recorder.event_hooks() if recorder is not None else None
    client = httpx.AsyncClient(
        timeout=DEFAULT_TIMEOUT,
        headers={"User-Agent": DEFAULT_USER_AGENT, **dict(headers or {})},
        event_hooks=hooks,
        transport=transport,
        follow_redirects=True,
    )
    if recorder is not None:
        _RECORDERS[client] = recorder
    return client


def _recorder_of(client: httpx.AsyncClient) -> Recorder | None:
    return _RECORDERS.get(client)


async def fetch(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    now: datetime | None = None,
    min_retry_after: float | None = None,
) -> httpx.Response:
    """GET ``url``; return the 2xx response or raise a ``ProviderError``.

    ``min_retry_after`` raises the back-off of a 429 to at least that many seconds (Google
    News answers 429 with a CAPTCHA page and no useful ``Retry-After``).
    """
    request = client.build_request("GET", url, params=params, headers=headers)
    try:
        response = await client.send(request)
    except httpx.HTTPError as exc:
        recorder = _recorder_of(client)
        if recorder is not None:
            recorder.record_exception(request, exc)
        raise classify_http(exc, now=now) from exc
    if response.is_success:
        return response
    err = classify_http(response, now=now)
    if isinstance(err, RateLimited) and min_retry_after is not None:
        err = RateLimited(max(err.retry_after or 0.0, min_retry_after))
    raise err
