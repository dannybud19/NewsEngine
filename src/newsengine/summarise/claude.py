"""Live summariser on the Anthropic API (ARCH 11, research 07 sections 2 and 7) [O-02, D-13].

Call shape (O-02, verified in research 07):

- ``model="claude-sonnet-5-5"`` from config, ``max_tokens=400``
- ``thinking={"type": "between_tools"}`` (``{"type": "disabled"}`` is a 400 on this model)
- ``output_config={"effort": "low", "format": {"type": "json_schema", "schema": ...}}``
- no ``tools`` and never ``tool_choice`` (forced tool use is a 400 on Sonnet 5.5)
- the SDK's own retries are off (``max_retries=0``); :meth:`_create_with_retry` retries only
  transient errors, never ``enforced_spend_limit_reached`` or auth errors
- ``messages.create`` + our own Pydantic validation (:mod:`.guard`), so the fake and real
  paths share one validator

The client is injectable, so tests pass a stub and never touch the network. Without a stub
the ``AsyncAnthropic`` client is built lazily, and only if an API key exists.

SDK errors are mapped to our own error types (research 07 section 7 step 5); the
:class:`SummaryService` decides what each one does to the breaker.
"""

from __future__ import annotations

from typing import Any

import anthropic

from newsengine.clock import Clock
from newsengine.config import SummariserSettings
from newsengine.summarise.base import (
    SpendCapReached,
    SummariserAuthError,
    SummariserBadRequest,
    SummariserError,
    SummariserRefused,
    SummariserTransient,
    SummaryRequest,
    SummaryResult,
    Usage,
)
from newsengine.summarise.budget import cost_usd
from newsengine.summarise.guard import validate_and_build
from newsengine.summarise.prompt import SUMMARY_SCHEMA, SYSTEM_PROMPT, render_user_prompt

MAX_BACKOFF_S = 8.0
THINKING_OFF: dict[str, str] = {"type": "between_tools"}
CONSOLE_LIMIT_TEXT = "reached your specified api usage limits"

_SPEND_CAP_ERRORS: tuple[type[BaseException], ...] = tuple(
    getattr(anthropic, n)
    for n in (
        "EnforcedSpendLimitReachedError",
        "ContractSpendLimitReachedError",
        "LinkedOrganizationSpendLimitReachedError",
    )
    if hasattr(anthropic, n)
)
_AUTH_ERRORS: tuple[type[BaseException], ...] = tuple(
    getattr(anthropic, n)
    for n in ("AuthenticationError", "PermissionDeniedError", "PaymentRequiredError")
    if hasattr(anthropic, n)
)
_TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    anthropic.APITimeoutError,
    anthropic.APIConnectionError,
)


def map_sdk_error(exc: BaseException) -> SummariserError:
    """SDK exception -> our error type (research 07 section 7 step 5)."""
    text = str(exc)
    if isinstance(exc, _SPEND_CAP_ERRORS):
        return SpendCapReached(f"{type(exc).__name__}: {text}")
    if isinstance(exc, anthropic.BadRequestError) and CONSOLE_LIMIT_TEXT in text.lower():
        return SpendCapReached(f"console spend limit: {text}")
    if isinstance(exc, _AUTH_ERRORS):
        return SummariserAuthError(f"{type(exc).__name__}: {text}")
    if isinstance(exc, _TRANSIENT_ERRORS):
        return SummariserTransient(f"{type(exc).__name__}: {text}")
    if isinstance(exc, anthropic.BadRequestError):
        return SummariserBadRequest(f"{type(exc).__name__}: {text}")
    if isinstance(exc, anthropic.APIStatusError):
        return SummariserTransient(f"{type(exc).__name__}: {text}")
    return SummariserTransient(f"{type(exc).__name__}: {text}")


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class ClaudeSummariser:
    def __init__(
        self,
        cfg: SummariserSettings,
        client: Any | None = None,
        *,
        api_key: str | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.cfg = cfg
        self._client = client
        self._api_key = api_key or None
        self._clock = clock
        self.calls = 0  # logical summarise() calls
        self.attempts = 0  # HTTP requests sent (our retries included)

    @property
    def available(self) -> bool:
        """A stub client was injected, or a key exists to build the real one."""
        return self._client is not None or self._api_key is not None

    def _get_client(self) -> Any:
        if self._client is None:
            if self._api_key is None:
                raise SummariserAuthError("missing ANTHROPIC_API_KEY")
            # max_retries=0: the SDK would otherwise retry a 429 enforced_spend_limit_reached
            # (a RateLimitError subclass). We retry transient errors ourselves (PR #14 review).
            self._client = anthropic.AsyncAnthropic(
                api_key=self._api_key, max_retries=0, timeout=self.cfg.timeout_s
            )
        return self._client

    def request_kwargs(self, req: SummaryRequest) -> dict[str, Any]:
        """The exact ``messages.create`` arguments (tests assert this shape) [O-02]."""
        return {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "system": SYSTEM_PROMPT,
            "thinking": dict(THINKING_OFF),
            "output_config": {
                "effort": self.cfg.effort,
                "format": {"type": "json_schema", "schema": SUMMARY_SCHEMA},
            },
            "messages": [{"role": "user", "content": render_user_prompt(req)}],
        }

    def _usage(self, msg: Any) -> Usage:
        u = _attr(msg, "usage")
        tin = int(_attr(u, "input_tokens", 0) or 0)
        tout = int(_attr(u, "output_tokens", 0) or 0)
        return Usage(
            input_tokens=tin,
            output_tokens=tout,
            cost_usd=cost_usd(tin, tout, self.cfg.prices_per_mtok),
        )

    async def summarise(self, req: SummaryRequest) -> SummaryResult:
        text, usage, model = await self.complete(self.request_kwargs(req))
        return validate_and_build(
            req, text, usage, model=model, created_at=req.as_of, max_words=self.cfg.max_words
        )

    async def complete(self, kwargs: dict[str, Any]) -> tuple[str, Usage, str]:
        """One call: the answer's text, what it cost and the model that gave it."""
        client = self._get_client()
        self.calls += 1
        msg = await self._create_with_retry(client, kwargs)
        usage = self._usage(msg)
        if _attr(msg, "stop_reason") == "refusal":
            raise SummariserRefused(str(_attr(msg, "stop_details") or "refusal"), usage=usage)
        text = "".join(
            str(_attr(b, "text", ""))
            for b in (_attr(msg, "content") or [])
            if _attr(b, "type") == "text"
        )
        return text, usage, str(_attr(msg, "model", None) or self.cfg.model)

    async def _create_with_retry(self, client: Any, kwargs: dict[str, Any]) -> Any:
        """Up to ``retry_attempts`` requests, retrying only transient errors (429 rate limit,
        5xx, 529, timeouts, connection errors). Spend cap, auth and bad requests are raised
        after exactly one request. Backoff runs on the injected clock (0.5 s doubling, max 8 s,
        or ``retry-after`` when the server sends one, capped at 8 s)."""
        attempts = max(1, self.cfg.retry_attempts)
        backoff = self.cfg.retry_backoff_s
        for attempt in range(1, attempts + 1):
            self.attempts += 1
            try:
                return await client.messages.create(**kwargs)
            except anthropic.APIError as exc:
                err = map_sdk_error(exc)
                if not isinstance(err, SummariserTransient) or attempt == attempts:
                    raise err from exc
                delay = min(_retry_after(exc, backoff), MAX_BACKOFF_S)
                if self._clock is not None and delay > 0:
                    await self._clock.sleep(delay)
                backoff = min(backoff * 2, MAX_BACKOFF_S)
        raise AssertionError("unreachable")  # pragma: no cover


def _retry_after(exc: BaseException, default: float) -> float:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    value = headers.get("retry-after") if headers is not None else None
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default
