"""Answer HTTP requests from recordings by Clock time (ARCH 7.4) [D-14, O-06].

``ReplayTransport`` plugs into ``httpx.AsyncClient(transport=...)``, so adapters run their
normal parsers in replay. For each request it finds the recordings with the same
(method, URL without query, scrubbed params), optionally filtered to one provider, and
returns the latest one whose ``ts <= clock.now()``. It never answers from the future.

- recorded HTTP errors (429, 5xx) replay as those responses, ``Retry-After`` included;
- recorded transport failures (``kind == "error"``) replay as the same httpx exception;
- no recording at or before now -> HTTP 503, which adapters map to a transient error.
"""

from __future__ import annotations

import bisect
import gzip
import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.recording.recorder import scrub_params, split_url

Key = tuple[str, str, tuple[tuple[str, str], ...]]

_ERRORS: dict[str, type[httpx.TransportError]] = {
    "ConnectError": httpx.ConnectError,
    "ConnectTimeout": httpx.ConnectTimeout,
    "ReadTimeout": httpx.ReadTimeout,
    "WriteTimeout": httpx.WriteTimeout,
    "PoolTimeout": httpx.PoolTimeout,
    "TimeoutException": httpx.ReadTimeout,
    "TimeoutError": httpx.ReadTimeout,
    "ReadError": httpx.ReadError,
    "RemoteProtocolError": httpx.RemoteProtocolError,
}


def _read_text(path: Path) -> str:
    if path.suffix == ".gz":
        return gzip.decompress(path.read_bytes()).decode("utf-8")
    return path.read_text(encoding="utf-8")


def load_lines(source: Path | Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lines from a JSONL file (``.jsonl`` or gzipped ``.jsonl.gz``), a directory of them
    (recursive), or an in-memory list."""
    if not isinstance(source, Path):
        return list(source)
    if source.is_dir():
        files = sorted([*source.rglob("*.jsonl"), *source.rglob("*.jsonl.gz")])
    else:
        files = [source]
    out: list[dict[str, Any]] = []
    for path in files:
        for raw in _read_text(path).splitlines():
            if raw.strip():
                out.append(json.loads(raw))
    return out


def _key(method: str, url: str, params: Iterable[tuple[str, str]]) -> Key:
    return method.upper(), url, tuple(scrub_params(params))


class ReplayTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        recordings: Path | Iterable[dict[str, Any]],
        clock: Clock,
        *,
        provider: str | None = None,
    ) -> None:
        self.clock = clock
        self.provider = provider
        self._index: dict[Key, tuple[list[datetime], list[dict[str, Any]]]] = {}
        lines = [
            ln
            for ln in load_lines(recordings)
            if "req" in ln and (provider is None or ln["provider"] == provider)
        ]
        lines.sort(key=lambda ln: datetime.fromisoformat(ln["ts"]))
        for ln in lines:
            req = ln["req"]
            base, query = split_url(req["url"])
            recorded = req.get("params") or []
            pairs = recorded.items() if isinstance(recorded, dict) else recorded
            params = list(query) + [(str(k), str(v)) for k, v in pairs]
            times, rows = self._index.setdefault(_key(req["method"], base, params), ([], []))
            times.append(datetime.fromisoformat(ln["ts"]))
            rows.append(ln)
        self.misses = 0

    def lookup(self, request: httpx.Request) -> dict[str, Any] | None:
        base, query = split_url(request.url)
        entry = self._index.get(_key(request.method, base, query))
        if entry is None:
            return None
        times, rows = entry
        idx = bisect.bisect_right(times, self.clock.now())
        return rows[idx - 1] if idx else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        line = self.lookup(request)
        if line is None:
            self.misses += 1
            return httpx.Response(
                503, json={"error": "no recording at or before this time"}, request=request
            )
        if line.get("kind") == "error" or line.get("status") is None:
            exc_type = _ERRORS.get(str(line.get("error")), httpx.ConnectError)
            raise exc_type(f"replayed {line.get('error')}", request=request)
        body = line.get("body")
        return httpx.Response(
            int(line["status"]),
            headers=line.get("resp_headers") or {},
            content=(body or "").encode("utf-8"),
            request=request,
        )
