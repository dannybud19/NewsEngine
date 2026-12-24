"""The error vocabulary every adapter maps into (ARCH 6, 7.1) [O-08, O-26, O-43].

Adapters only translate: they turn HTTP status codes and transport exceptions into these
classes (``classify_http``), and the failover chain decides what each one means:

| Error            | Chain reaction                                  | Retried? |
|------------------|-------------------------------------------------|----------|
| TransientError   | breaker failure (connect errors may be rolled   | yes      |
|                  | back by the network gate)                       |          |
| RateLimited      | breaker trips for Retry-After                   | no       |
| AuthError        | breaker opens for the long cooldown             | no       |
| BadData          | breaker opens for the long cooldown             | no       |
| StaleData        | next provider; breaker untouched                | no       |
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from newsengine.logging import mask_text


class ProviderError(Exception):
    """Base class. ``provider`` is filled in by the chain when it knows it."""

    def __init__(self, message: str = "", *, provider: str | None = None) -> None:
        super().__init__(message or self.__class__.__name__)
        self.provider = provider


class TransientError(ProviderError):
    """Timeouts, connection failures, 5xx. ``is_connect`` marks connect/DNS failures, the only
    kind the network gate counts as "offline" [O-43]."""

    def __init__(
        self, message: str = "", *, is_connect: bool = False, provider: str | None = None
    ) -> None:
        super().__init__(message, provider=provider)
        self.is_connect = is_connect


class RateLimited(ProviderError):
    def __init__(
        self, retry_after: float | None = None, message: str = "", *, provider: str | None = None
    ) -> None:
        super().__init__(message or f"rate limited (retry after {retry_after})", provider=provider)
        self.retry_after = retry_after


class AuthError(ProviderError):
    """401/403: bad or missing key. Retrying will not help."""


class BadData(ProviderError):
    """Malformed body, unexpected 4xx, or a response that fails validation."""


class StaleData(ProviderError):
    """The provider answered, but its data is too old (provider timestamp, or unchanged while
    a second source moved). ``data`` keeps the answer so a caller can still show it marked
    stale [O-26]."""

    def __init__(self, message: str = "", *, data: Any = None, provider: str | None = None):
        super().__init__(message, provider=provider)
        self.data = data


class QuotaExhausted(ProviderError):
    """The daily quota for this provider is used up (normal calls stop at the reserve)."""


class BreakerOpen(ProviderError):
    """The provider's circuit breaker is open."""


class Offline(ProviderError):
    """The network gate says the machine is offline: nothing was attempted [O-43]."""


class AllProvidersFailed(ProviderError):
    """Every eligible provider failed or was skipped. ``errors`` maps provider name to the last
    error (or a skip reason), in the order they were considered."""

    def __init__(self, errors: dict[str, Exception], message: str = "") -> None:
        detail = ", ".join(f"{k}: {type(v).__name__}" for k, v in errors.items()) or "none"
        super().__init__(message or f"all providers failed ({detail})")
        self.errors = errors

    def stale_data(self) -> list[tuple[str, Any]]:
        """Answers that were rejected only for being stale, best first."""
        return [(k, e.data) for k, e in self.errors.items() if isinstance(e, StaleData)]


_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)


def error_text(exc: BaseException, limit: int = 200) -> str:
    """One line for ``ProviderStatus.last_error``: what went wrong, never a key and
    never a URL."""
    return _URL.sub("<url>", mask_text(" ".join(f"{type(exc).__name__}: {exc}".split())))[:limit]


# ---------------------------------------------------------------- classification


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """``Retry-After`` as seconds: an integer, or an HTTP date (needs ``now``)."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    if now is None:
        return None
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - now).total_seconds())


def classify_http(
    response_or_exc: httpx.Response | BaseException, *, now: datetime | None = None
) -> ProviderError:
    """Map an HTTP response (non-2xx) or a transport exception to a :class:`ProviderError`."""
    item = response_or_exc
    if isinstance(item, ProviderError):
        return item
    if isinstance(item, httpx.Response):
        code = item.status_code
        if code == 429:
            return RateLimited(parse_retry_after(item.headers.get("retry-after"), now))
        if code in (401, 403):
            return AuthError(f"HTTP {code}")
        if code in (408, 425) or code >= 500:
            return TransientError(f"HTTP {code}")
        if code >= 400:
            return BadData(f"HTTP {code}")
        return BadData(f"unexpected HTTP {code}")
    if isinstance(item, (httpx.ConnectError, httpx.ConnectTimeout)):
        return TransientError(f"connect failed: {item}", is_connect=True)
    if isinstance(item, (httpx.TimeoutException, TimeoutError)):
        return TransientError(f"timeout: {item}")
    if isinstance(item, (httpx.TransportError, ConnectionError)):
        return TransientError(f"transport: {item}", is_connect=isinstance(item, ConnectionError))
    if isinstance(item, (json.JSONDecodeError, ValueError, KeyError, TypeError)):
        return BadData(f"{type(item).__name__}: {item}")
    return TransientError(f"unexpected {type(item).__name__}: {item}")
