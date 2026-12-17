"""ClaudeSummariser against a stub client: the real parsing and error mapping, no network."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.config import Settings, SummariserSettings
from newsengine.localdb import LocalDB
from newsengine.models import BreakerState, ReasonStatus
from newsengine.summarise.base import (
    SpendCapReached,
    SummariserAuthError,
    SummariserBadRequest,
    SummariserTransient,
)
from newsengine.summarise.claude import ClaudeSummariser, map_sdk_error
from newsengine.summarise.service import (
    SummaryService,
    build_summary_service,
    next_month_start,
)
from tests.unit.summarise.helpers import T0, article, request

REQ = request(article(1, "Nvidia faces $4 billion export charge", "Rules cost $4 billion."))
GOOD = {
    "reason": "New US export rules bring a $4 billion charge.",
    "cited_ids": ["a1"],
    "catalyst_found": True,
    "confidence": "medium",
}


def message(body: Any = GOOD, *, stop_reason: str = "end_turn", text: str | None = None) -> Any:
    return SimpleNamespace(
        model="claude-sonnet-5-5",
        stop_reason=stop_reason,
        stop_details={"type": "refusal"} if stop_reason == "refusal" else None,
        content=[
            SimpleNamespace(type="thinking", thinking="..."),
            SimpleNamespace(type="text", text=text if text is not None else json.dumps(body)),
        ],
        usage=SimpleNamespace(input_tokens=1750, output_tokens=120),
    )


class StubMessages:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        item = self.responses.pop(0) if self.responses else message()
        if isinstance(item, BaseException):
            raise item
        return item


class StubClient:
    def __init__(self, *responses: Any) -> None:
        self.messages = StubMessages(list(responses))


DUMMY = "-".join(["not", "a", "real", "value"])  # never sent anywhere
REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _response(status: int) -> httpx2.Response:
    return httpx2.Response(
        status, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    )


def status_error(cls: type[anthropic.APIStatusError], status: int, msg: str = "x") -> Exception:
    return cls(msg, response=_response(status), body={"error": {"message": msg}})


def service(clock: FakeClock, client: StubClient, db: LocalDB | None = None) -> SummaryService:
    settings = Settings(_env_file=None, summariser={"retry_backoff_s": 0.0})
    return build_summary_service(settings, clock, db or LocalDB(), client=client)


# ------------------------------------------------------------------ call shape


async def test_request_shape() -> None:
    client = StubClient(message())
    res = await ClaudeSummariser(SummariserSettings(), client).summarise(REQ)
    kwargs = client.messages.calls[0]
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["thinking"] == {"type": "between_tools"}
    assert kwargs["output_config"]["format"]["type"] == "json_schema"
    assert kwargs["output_config"]["effort"] == "low"
    assert kwargs["max_tokens"] == 400
    assert "tools" not in kwargs and "tool_choice" not in kwargs
    assert kwargs["messages"][0]["role"] == "user"
    assert res.status is ReasonStatus.SUMMARISED
    assert res.cited_ids == ("art1",)
    assert res.input_tokens == 1750 and res.output_tokens == 120
    assert res.cost_usd == pytest.approx(1750 * 2 / 1e6 + 120 * 10 / 1e6)


async def test_full_service_happy_path(fake_clock: FakeClock) -> None:
    client = StubClient(message())
    svc = service(fake_clock, client)
    res = await svc.summarise(REQ)
    assert res.status is ReasonStatus.SUMMARISED
    assert svc.budget is not None and svc.budget.calls_today() == 1


# ------------------------------------------------------------------ failures


async def test_refusal_goes_to_fallback(fake_clock: FakeClock) -> None:
    client = StubClient(message(stop_reason="refusal"))
    svc = service(fake_clock, client)
    res = await svc.summarise(REQ)
    assert res.status is ReasonStatus.UNSUMMARISED
    assert res.reason == "Nvidia faces $4 billion export charge"
    assert any(e.startswith("refusal") for e in res.errors)
    assert len(client.messages.calls) == 1  # no retry
    assert svc.breaker.state is BreakerState.CLOSED


async def test_malformed_retried_once_then_fallback(fake_clock: FakeClock) -> None:
    client = StubClient(message(text="{oops"), message(text="still not json"))
    svc = service(fake_clock, client)
    res = await svc.summarise(REQ)
    assert res.status is ReasonStatus.UNSUMMARISED
    assert len(client.messages.calls) == 2
    client2 = StubClient(message(text="{oops"), message())
    res2 = await service(fake_clock, client2).summarise(REQ)
    assert res2.status is ReasonStatus.SUMMARISED
    assert any(e.startswith("guard_failure:malformed") for e in res2.errors)


async def test_spend_limit_opens_breaker_until_month_end(fake_clock: FakeClock) -> None:
    err = status_error(anthropic.EnforcedSpendLimitReachedError, 429, "enforced_spend_limit")
    client = StubClient(err)
    svc = service(fake_clock, client)
    res = await svc.summarise(REQ)
    assert res.status is ReasonStatus.UNSUMMARISED
    until = datetime(2027, 1, 1, tzinfo=UTC)
    assert next_month_start(fake_clock.now()) == until
    assert svc.breaker.state is BreakerState.OPEN
    assert svc.breaker.open_for == pytest.approx((until - T0).total_seconds())
    # still open one minute before the 1st; nothing reaches the client
    fake_clock.advance((until - T0).total_seconds() - 60)
    other = request(article(2, "Another story"), story_id="story-2")
    assert "breaker_open" in (await svc.summarise(other)).errors
    assert len(client.messages.calls) == 1
    fake_clock.advance(61)
    assert svc.breaker.state is BreakerState.HALF_OPEN


async def test_console_limit_400_is_spend_cap() -> None:
    err = status_error(
        anthropic.BadRequestError, 400, "You have reached your specified API usage limits."
    )
    assert isinstance(map_sdk_error(err), SpendCapReached)
    assert isinstance(
        map_sdk_error(status_error(anthropic.BadRequestError, 400)), SummariserBadRequest
    )


async def test_auth_error_disables_until_restart(fake_clock: FakeClock) -> None:
    db = LocalDB()
    client = StubClient(status_error(anthropic.AuthenticationError, 401))
    svc = service(fake_clock, client, db)
    assert (await svc.summarise(REQ)).status is ReasonStatus.UNSUMMARISED
    other = request(article(2, "Another story"), story_id="story-2")
    res = await svc.summarise(other)
    assert "disabled:auth" in res.errors
    assert len(client.messages.calls) == 1
    # a restart builds a fresh service, which tries again
    client2 = StubClient(message())
    assert (await service(fake_clock, client2, db).summarise(REQ)).status is ReasonStatus.SUMMARISED


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (status_error(anthropic.AuthenticationError, 401), SummariserAuthError),
        (status_error(anthropic.PermissionDeniedError, 403), SummariserAuthError),
        (status_error(anthropic.RateLimitError, 429), SummariserTransient),
        (status_error(anthropic.OverloadedError, 529), SummariserTransient),
        (status_error(anthropic.InternalServerError, 500), SummariserTransient),
        (status_error(anthropic.NotFoundError, 404), SummariserTransient),
        (
            anthropic.APITimeoutError(request=httpx2.Request("POST", "https://x.invalid")),
            SummariserTransient,
        ),
        (
            anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x.invalid")),
            SummariserTransient,
        ),
    ],
)
def test_error_mapping(exc: Exception, expected: type[Exception]) -> None:
    assert isinstance(map_sdk_error(exc), expected)


async def test_three_transient_failures_open_breaker_for_five_minutes(
    fake_clock: FakeClock,
) -> None:
    # each summarise() makes 3 HTTP attempts (our own retry) before giving up
    errs = [status_error(anthropic.OverloadedError, 529) for _ in range(9)]
    client = StubClient(*errs)
    svc = service(fake_clock, client)
    for i in range(3):
        await svc.summarise(request(article(i, f"Story {i}"), story_id=f"s{i}"))
    assert svc.breaker.state is BreakerState.OPEN
    res = await svc.summarise(request(article(9, "Later"), story_id="s9"))
    assert "breaker_open" in res.errors
    assert len(client.messages.calls) == 9
    fake_clock.advance(300)
    later = request(article(9, "Nvidia takes $4 billion charge"), story_id="s9")
    res = await svc.summarise(later)
    assert res.status is ReasonStatus.SUMMARISED  # half-open trial succeeded
    assert svc.breaker.state is BreakerState.CLOSED


async def test_no_key_means_fallback_only(
    clean_env: Path, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a client must never be constructed without a key")

    monkeypatch.setattr(anthropic, "AsyncAnthropic", boom)
    settings = Settings(_env_file=None)
    assert settings.anthropic_api_key is None
    with capture_logs() as logs:
        svc = build_summary_service(settings, fake_clock, LocalDB())
        first = await svc.summarise(REQ)
        await svc.summarise(request(article(2, "Two"), story_id="s2"))
    assert svc.primary is None
    assert first.status is ReasonStatus.UNSUMMARISED
    assert "disabled:no_api_key" in first.errors
    assert [entry["event"] for entry in logs] == ["summariser_disabled"]


async def test_disabled_by_config(clean_env: Path, fake_clock: FakeClock) -> None:
    settings = Settings(_env_file=None, summariser={"enabled": False})
    svc = build_summary_service(settings, fake_clock, LocalDB(), client=StubClient())
    assert "disabled:config" in (await svc.summarise(REQ)).errors


def test_lazy_client_built_only_with_key(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[dict[str, Any]] = []

    class FakeAsync:
        def __init__(self, **kwargs: Any) -> None:
            built.append(kwargs)

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeAsync)
    s = ClaudeSummariser(SummariserSettings(), api_key=DUMMY)
    assert built == []  # lazy
    s._get_client()
    assert built[0]["max_retries"] == 0 and built[0]["timeout"] == 30.0
    with pytest.raises(SummariserAuthError):
        ClaudeSummariser(SummariserSettings())._get_client()


async def test_hard_timeout_counts_as_transient(fake_clock: FakeClock) -> None:
    class Hangs:
        async def create(self, **kwargs: Any) -> Any:
            await fake_clock.sleep(10_000)

    client = SimpleNamespace(messages=Hangs())
    svc = service(fake_clock, client)  # type: ignore[arg-type]
    task = __import__("asyncio").ensure_future(svc.summarise(REQ))
    await fake_clock.run_until(T0 + timedelta(seconds=9))
    res = await task
    assert "deadline" in res.errors
    await fake_clock.run_until(T0 + timedelta(seconds=46))
    assert await svc.late_result(REQ) is None
    assert svc.breaker.failures == 1


# ------------------------------------------------------------------ real SDK, mock transport


def _sdk_with_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Any
) -> tuple[ClaudeSummariser, list[dict[str, Any]]]:
    """A ClaudeSummariser whose lazily built AsyncAnthropic talks to an httpx MockTransport."""
    built: list[dict[str, Any]] = []
    real = anthropic.AsyncAnthropic

    def factory(**kwargs: Any) -> Any:
        built.append(kwargs)
        transport = httpx2.MockTransport(handler)
        return real(**kwargs, http_client=httpx2.AsyncClient(transport=transport))

    monkeypatch.setattr(anthropic, "AsyncAnthropic", factory)
    cfg = SummariserSettings(retry_backoff_s=0.0)
    return ClaudeSummariser(cfg, api_key=DUMMY), built


async def test_spend_limit_is_never_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        body = {
            "type": "error",
            "error": {
                "type": "rate_limit_error",
                "message": "spend limit reached",
                "details": {"error_code": "enforced_spend_limit_reached"},
            },
        }
        return httpx2.Response(429, json=body)

    summariser, built = _sdk_with_transport(monkeypatch, handler)
    with pytest.raises(SpendCapReached):
        await summariser.summarise(REQ)
    assert attempts == 1
    assert built[0]["max_retries"] == 0


async def test_auth_error_is_never_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        body = {"type": "error", "error": {"type": "authentication_error", "message": "bad"}}
        return httpx2.Response(401, json=body)

    summariser, _ = _sdk_with_transport(monkeypatch, handler)
    with pytest.raises(SummariserAuthError):
        await summariser.summarise(REQ)
    assert attempts == 1


async def test_transient_errors_retried_by_us_then_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            body = {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
            return httpx2.Response(529, json=body)
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": json.dumps(GOOD)}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1750, "output_tokens": 120},
            },
        )

    summariser, _ = _sdk_with_transport(monkeypatch, handler)
    res = await summariser.summarise(REQ)
    assert res.status is ReasonStatus.SUMMARISED
    assert attempts == 3 and summariser.attempts == 3


async def test_retry_backoff_runs_on_the_clock(fake_clock: FakeClock) -> None:
    import asyncio

    client = StubClient(status_error(anthropic.OverloadedError, 529), message())
    summariser = ClaudeSummariser(SummariserSettings(), client, clock=fake_clock)
    task = asyncio.ensure_future(summariser.summarise(REQ))
    await fake_clock.settle()
    assert not task.done() and len(client.messages.calls) == 1
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=0.5))
    assert (await task).status is ReasonStatus.SUMMARISED
    assert len(client.messages.calls) == 2


async def test_half_open_probe_resolved_when_retry_is_refused_by_budget(
    fake_clock: FakeClock,
) -> None:
    """Re-review #14: probe gets a malformed reply, the retry is refused by the per-story cap;
    the probe must still resolve, so a fresh budget the next day can call again."""
    db = LocalDB()
    overloaded = [status_error(anthropic.OverloadedError, 529) for _ in range(9)]
    client = StubClient(*overloaded, message(text="{oops"), message())
    svc = service(fake_clock, client, db)
    for i in range(3):
        await svc.summarise(request(article(i, f"Story {i}"), story_id=f"s{i}"))
    assert svc.breaker.state is BreakerState.OPEN
    fake_clock.advance(301)
    assert svc.budget is not None
    svc.budget.record(story_id="story-1")
    svc.budget.record(story_id="story-1")  # the probe will be story-1's 3rd call today
    res = await svc.summarise(REQ)
    assert res.status is ReasonStatus.UNSUMMARISED
    assert "budget:per_story_per_day" in res.errors
    assert len(client.messages.calls) == 10  # the malformed reply was not retried
    assert svc.breaker.state is BreakerState.CLOSED  # probe resolved, not stuck half-open
    fake_clock.advance(86_400)
    res = await svc.summarise(REQ)
    assert res.status is ReasonStatus.SUMMARISED
    assert len(client.messages.calls) == 11


async def test_cancelled_probe_is_released(fake_clock: FakeClock) -> None:
    import asyncio

    class Hangs:
        async def create(self, **kwargs: Any) -> Any:
            await fake_clock.sleep(10_000)

    svc = service(fake_clock, SimpleNamespace(messages=Hangs()))  # type: ignore[arg-type]
    svc.breaker.trip(retry_after=1)
    fake_clock.advance(1)
    assert svc.breaker.state is BreakerState.HALF_OPEN
    task = asyncio.ensure_future(svc.summarise(REQ))
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=9))
    assert "deadline" in task.result().errors
    await svc.aclose()  # cancels the in-flight probe call
    assert svc.breaker.allow()  # the probe slot was handed back
