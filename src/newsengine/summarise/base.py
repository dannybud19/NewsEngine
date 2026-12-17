"""Summariser interface, request/result models and error types (ARCH 11) [D-13, O-02].

Claude only explains; every number an alert shows comes from code. A summariser takes a
:class:`SummaryRequest` (the move plus up to 8 articles) and returns a :class:`SummaryResult`
with a one-sentence ``reason`` and the ids of the articles it relied on.

Implementations: ``ClaudeSummariser`` (live), ``FakeSummariser`` (tests),
``HeadlineFallbackSummariser`` (no key, budget spent, API down) and ``CachedSummariser``
(replay, never calls the API).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from newsengine.models import ReasonStatus, Session, UtcDatetime, sha1_hex

MAX_ARTICLES = 8
NO_CATALYST_TEXT = "No clear catalyst found in recent news."
NO_NEWS_TEXT = "No news found yet."


class SummaryConfidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class SummaryArticle(BaseModel):
    """One article as the summariser sees it. ``outlets`` is how many distinct outlets carried
    the story at this article (the fallback ranks by it, research 07 section 7)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    source: str
    published_at: UtcDatetime
    title: str
    snippet: str | None = None
    url: str | None = None
    outlets: int = Field(default=1, ge=0)


class SummaryRequest(BaseModel):
    """Everything the summariser may use. Article text is untrusted (research 07 section 4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    company: str
    move_pct: float | None = None
    from_price: float | None = None
    to_price: float | None = None
    window: str = "today"
    session: Session
    as_of: UtcDatetime
    story_id: str
    story_version: str
    articles: tuple[SummaryArticle, ...] = Field(default=(), max_length=MAX_ARTICLES)


class Usage(BaseModel):
    """Tokens and dollars spent by one API call (0 for fakes and fallbacks)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cost_usd=self.cost_usd + other.cost_usd,
        )


class SummaryResult(BaseModel):
    """A validated reason. ``status`` says where it came from:

    - ``summarised``: Claude (or the fake) found a catalyst and passed every guard
    - ``no_catalyst``: the model said the articles do not explain the move
    - ``unsummarised``: fallback headline or template (no API, budget, error, deadline)
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: str
    cited_ids: tuple[str, ...] = ()
    catalyst_found: bool = False
    confidence: SummaryConfidence = SummaryConfidence.LOW
    status: ReasonStatus
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    created_at: UtcDatetime
    errors: tuple[str, ...] = ()
    trimmed: bool = False

    @property
    def is_model_output(self) -> bool:
        """True when the reason came from a model and passed the guards (worth caching)."""
        return self.status in (ReasonStatus.SUMMARISED, ReasonStatus.NO_CATALYST)


@runtime_checkable
class Summariser(Protocol):
    async def summarise(self, req: SummaryRequest) -> SummaryResult: ...


def story_version(article_ids: list[str] | tuple[str, ...]) -> str:
    """Cache key part: a hash of the sorted article ids in a story (research 07 section 6).
    The move bucket is not part of it: re-summarising on move buckets was cut by O-46."""
    return sha1_hex("|".join(sorted(set(article_ids))))[:16]


# ------------------------------------------------------------------ errors


class SummariserError(Exception):
    """Base class. ``usage`` carries what a failed call still cost, for the budget."""

    code = "error"

    def __init__(self, detail: str = "", *, usage: Usage | None = None) -> None:
        super().__init__(detail or self.code)
        self.detail = detail or self.code
        self.usage = usage


class GuardFailure(SummariserError):
    """The response failed a guardrail (research 07 section 5). ``reason`` names the check."""

    code = "guard_failure"

    def __init__(self, reason: str, *, usage: Usage | None = None) -> None:
        super().__init__(reason, usage=usage)
        self.reason = reason


class SummariserRefused(SummariserError):
    """``stop_reason == "refusal"``: fall back, never retry."""

    code = "refusal"


class SpendCapReached(SummariserError):
    """Anthropic's spend cap (429 enforced_spend_limit_reached, or the Console limit 400):
    open the breaker until 00:00 UTC on the 1st of next month."""

    code = "spend_cap"


class SummariserAuthError(SummariserError):
    """401 / 403 / 402 billing: disable the summariser until restart."""

    code = "auth"


class SummariserTransient(SummariserError):
    """429, 529, 5xx, timeouts, connection errors: the SDK already retried; count toward the
    breaker and fall back now."""

    code = "transient"


class SummariserBadRequest(SummariserError):
    """400 that is our bug (schema, params). No retry."""

    code = "bad_request"


def created_now(req: SummaryRequest, now: datetime | None) -> datetime:
    return now if now is not None else req.as_of
