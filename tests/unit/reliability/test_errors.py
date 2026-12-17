"""classify_http maps HTTP results and transport failures to the chain's vocabulary."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from newsengine.reliability.errors import (
    AllProvidersFailed,
    AuthError,
    BadData,
    ProviderError,
    RateLimited,
    StaleData,
    TransientError,
    classify_http,
    parse_retry_after,
)

REQ = httpx.Request("GET", "https://example.test/q")


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, RateLimited),
        (401, AuthError),
        (403, AuthError),
        (500, TransientError),
        (503, TransientError),
        (408, TransientError),
        (404, BadData),
        (302, BadData),
    ],
)
def test_status_codes(status: int, expected: type[ProviderError]) -> None:
    assert type(classify_http(httpx.Response(status, request=REQ))) is expected


def test_retry_after_seconds_and_http_date() -> None:
    err = classify_http(httpx.Response(429, headers={"Retry-After": "42"}, request=REQ))
    assert isinstance(err, RateLimited) and err.retry_after == 42
    now = datetime(2026, 12, 17, 14, 0, 0, tzinfo=UTC)
    assert parse_retry_after("Thu, 17 Dec 2026 14:02:00 GMT", now) == 120
    assert parse_retry_after("Thu, 17 Dec 2026 14:02:00 GMT") is None  # no clock, no guess
    assert parse_retry_after("soon", now) is None
    assert parse_retry_after(None) is None
    assert parse_retry_after("-5") == 0


@pytest.mark.parametrize(
    ("exc", "expected", "is_connect"),
    [
        (httpx.ConnectError("dns", request=REQ), TransientError, True),
        (httpx.ConnectTimeout("slow", request=REQ), TransientError, True),
        (httpx.ReadTimeout("slow", request=REQ), TransientError, False),
        (TimeoutError(), TransientError, False),
        (httpx.RemoteProtocolError("bye", request=REQ), TransientError, False),
        (ConnectionRefusedError(), TransientError, True),
        (json.JSONDecodeError("bad", "doc", 0), BadData, False),
        (KeyError("c"), BadData, False),
        (RuntimeError("odd"), TransientError, False),
    ],
)
def test_exceptions(exc: BaseException, expected: type, is_connect: bool) -> None:
    err = classify_http(exc)
    assert type(err) is expected
    if isinstance(err, TransientError):
        assert err.is_connect is is_connect


def test_provider_errors_pass_through() -> None:
    original = StaleData("old", data={"c": 1})
    assert classify_http(original) is original
    failed = AllProvidersFailed({"a": original, "b": AuthError("x")})
    assert "a: StaleData" in str(failed) and failed.stale_data() == [("a", {"c": 1})]
