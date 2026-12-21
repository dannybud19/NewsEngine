"""Record every provider HTTP exchange to JSONL, with secrets scrubbed (ARCH 7.4) [D-14, O-06,
O-32, O-45].

One file per provider per UTC day: ``<dir>/YYYY-MM-DD/<provider>.jsonl``. One line per
exchange::

    {"ts", "provider", "kind", "req": {"method", "url", "params": [[k, v], ...], "headers"},
     "status", "latency_ms", "resp_headers", "body", "error"}

Scrubbing happens before anything touches disk:

- query params named like a key (``token``, ``apikey``, ``api_key``, ``x-api-key``,
  ``api_token``, ``key`` ..., any case, ``-`` or ``_``) are dropped; repeated params are kept;
- request headers are not kept, except ``User-Agent``, which is written as
  ``"NewsEngine <redacted>"`` because the SEC one carries Danny's name and email [O-45];
- as a last line of defence every configured secret value (API keys, ``SEC_USER_AGENT``) is
  replaced by ``<redacted>`` anywhere in the serialised line, body included.

Failures (timeouts, connect errors, 429, 5xx) are recorded too, so failover replays.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from newsengine.clock import Clock
from newsengine.config import SECRET_FIELDS, Settings

REDACTED = "<redacted>"
REDACTED_UA = "NewsEngine <redacted>"
# Compared after lower-casing and removing "-" and "_", so api_key, API-KEY, apiKey, x-api-key,
# X_API_KEY, api_token, apiToken ... all match.
SECRET_PARAM_NAMES = frozenset(
    {
        "token",
        "key",
        "apikey",
        "xapikey",
        "apitoken",
        "authtoken",
        "accesstoken",
        "accesskey",
        "secret",
        "clientsecret",
        "password",
        "apcaapikeyid",
        "apcaapisecretkey",
    }
)
KEPT_RESPONSE_HEADERS = frozenset(
    {"content-type", "retry-after", "x-ratelimit-remaining", "x-ratelimit-reset"}
)
_T0 = "newsengine_t0"
_MIN_SECRET_LEN = 4  # never blank out tiny strings like "a" everywhere


def secret_values(settings: Settings) -> list[str]:
    """Every configured secret value, SEC_USER_AGENT included [O-45]."""
    out: list[str] = []
    for name in SECRET_FIELDS:
        value = getattr(settings, name)
        if value is not None and value.get_secret_value():
            out.append(value.get_secret_value())
    return out


def is_secret_param(name: str) -> bool:
    return name.lower().replace("-", "").replace("_", "") in SECRET_PARAM_NAMES


def scrub_params(params: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop key-like params. Returns (name, value) pairs sorted by name only (a stable sort),
    so repeated params like ``a=1&a=2`` are all kept, in their original order."""
    return sorted(
        ((str(k), str(v)) for k, v in params if not is_secret_param(str(k))),
        key=lambda kv: kv[0],
    )


def split_url(url: str | httpx.URL) -> tuple[str, list[tuple[str, str]]]:
    """``https://h/p?a=1`` -> (``https://h/p``, [("a", "1")])."""
    u = httpx.URL(str(url))
    return str(u.copy_with(query=None, fragment=None)), list(u.params.multi_items())


class Recorder:
    def __init__(
        self,
        dir: str | Path,
        clock: Clock,
        provider: str,
        *,
        secrets: Iterable[str] = (),
        kind: str = "http",
    ) -> None:
        self.dir = Path(dir)
        self.clock = clock
        self.provider = provider
        self.kind = kind
        self._summary_path: Path | None = None
        self._summary_lines: set[str] = set()
        # longest first, so a secret containing another is replaced whole
        self._secrets = sorted(
            {s for s in secrets if s and len(s) >= _MIN_SECRET_LEN}, key=len, reverse=True
        )

    @classmethod
    def from_settings(cls, settings: Settings, clock: Clock, provider: str) -> Recorder:
        return cls(settings.app.recordings_dir, clock, provider, secrets=secret_values(settings))

    # ------------------------------------------------------------ scrubbing
    def scrub(
        self,
        url: str | httpx.URL,
        params: Mapping[str, Any] | Iterable[tuple[str, Any]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[str, list[tuple[str, str]], dict[str, str]]:
        """Return (url without query, safe params as pairs, safe headers)."""
        base, query = split_url(url)
        items = list(query)
        if params is not None:
            pairs = params.items() if isinstance(params, Mapping) else params
            items += [(str(k), str(v)) for k, v in pairs]
        safe_headers: dict[str, str] = {}
        for name, _value in (headers or {}).items():
            if name.lower() == "user-agent":
                safe_headers["user-agent"] = REDACTED_UA
        return base, scrub_params(items), safe_headers

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
            encoded = json.dumps(secret)[1:-1]  # the same secret as it looks inside JSON
            if encoded != secret:
                text = text.replace(encoded, REDACTED)
        return text

    # ------------------------------------------------------------ writing
    def path_for(self, ts: datetime) -> Path:
        return self.dir / ts.date().isoformat() / f"{self.provider}.jsonl"

    def record_exchange(
        self,
        *,
        method: str,
        url: str | httpx.URL,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        status: int | None,
        latency_ms: float | None,
        body: str | None,
        resp_headers: Mapping[str, str] | None = None,
        error: str | None = None,
        ts: datetime | None = None,
    ) -> Path:
        ts = ts or self.clock.now()
        base, safe_params, safe_headers = self.scrub(url, params, headers)
        line = {
            "ts": ts.isoformat(),
            "provider": self.provider,
            "kind": "error" if error else self.kind,
            "req": {
                "method": method.upper(),
                "url": base,
                "params": [list(kv) for kv in safe_params],
                "headers": safe_headers,
            },
            "status": status,
            "latency_ms": None if latency_ms is None else round(latency_ms, 1),
            "resp_headers": {
                k.lower(): v
                for k, v in (resp_headers or {}).items()
                if k.lower() in KEPT_RESPONSE_HEADERS
            },
            "body": body,
            "error": error,
        }
        return self.append(ts, line)

    def append(self, ts: datetime, line: dict[str, Any]) -> Path:
        """Apply the same final secret scrub to HTTP and summary recordings."""
        text = self._redact(json.dumps(line, ensure_ascii=False, sort_keys=True))
        path = self.path_for(ts)
        if self.provider == "summaries":
            # Index just this day's scrubbed results. A cache hit may follow a restart.
            if path != self._summary_path:
                lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
                self._summary_lines = set(lines)
                self._summary_path = path
            if text in self._summary_lines:
                return path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")
        if self.provider == "summaries":
            self._summary_lines.add(text)
        return path

    # ------------------------------------------------------------ httpx hooks
    async def on_request(self, request: httpx.Request) -> None:
        request.extensions[_T0] = self.clock.mono()

    def _latency(self, request: httpx.Request) -> float | None:
        t0 = request.extensions.get(_T0)
        return None if t0 is None else (self.clock.mono() - float(t0)) * 1000.0

    async def on_response(self, response: httpx.Response) -> None:
        await response.aread()
        request = response.request
        self.record_exchange(
            method=request.method,
            url=request.url,
            headers=dict(request.headers),
            status=response.status_code,
            latency_ms=self._latency(request),
            body=response.text,
            resp_headers=dict(response.headers),
        )

    def record_exception(self, request: httpx.Request, exc: BaseException) -> None:
        """For the client wrapper (P3): httpx response hooks do not fire on exceptions."""
        self.record_exchange(
            method=request.method,
            url=request.url,
            headers=dict(request.headers),
            status=None,
            latency_ms=self._latency(request),
            body=None,
            error=type(exc).__name__,
        )

    def event_hooks(self) -> dict[str, list[Callable[[Any], Awaitable[None]]]]:
        """``httpx.AsyncClient(event_hooks=recorder.event_hooks())``."""
        return {"request": [self.on_request], "response": [self.on_response]}
