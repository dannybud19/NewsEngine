"""Live summariser on the Anthropic API (ARCH 11, research 07 sections 2 and 7) [O-02, D-13].

Call shape (O-02, verified in research 07):

- ``model="claude-sonnet-5-5"`` from config, ``max_tokens=400``
- ``thinking={"type": "between_tools"}`` (``{"type": "disabled"}`` is a 400 on this model)
- ``output_config={"effort": "low", "format": {"type": "json_schema", "schema": ...}}``
- no ``tools`` and never ``tool_choice`` (forced tool use is a 400 on Sonnet 5.5)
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
    ) -> None:
        self.cfg = cfg
        self._client = client
        self._api_key = api_key or None
        self.calls = 0

    @property
    def available(self) -> bool:
        """A stub client was injected, or a key exists to build the real one."""
        return self._client is not None or self._api_key is not None

    def _get_client(self) -> Any:
        if self._client is None:
            if self._api_key is None:
                raise SummariserAuthError("missing ANTHROPIC_API_KEY")
            self._client = anthropic.AsyncAnthropic(
                api_key=self._api_key, max_retries=2, timeout=self.cfg.timeout_s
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
        client = self._get_client()
        self.calls += 1
        try:
            msg = await client.messages.create(**self.request_kwargs(req))
        except anthropic.APIError as exc:
            raise map_sdk_error(exc) from exc
        usage = self._usage(msg)
        if _attr(msg, "stop_reason") == "refusal":
            raise SummariserRefused(str(_attr(msg, "stop_details") or "refusal"), usage=usage)
        text = "".join(
            str(_attr(b, "text", ""))
            for b in (_attr(msg, "content") or [])
            if _attr(b, "type") == "text"
        )
        return validate_and_build(
            req,
            text,
            usage,
            model=str(_attr(msg, "model", None) or self.cfg.model),
            created_at=req.as_of,
            max_words=self.cfg.max_words,
        )
