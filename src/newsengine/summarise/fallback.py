"""Template fallback: the top headline, marked unsummarised (research 07 section 7) [O-03, D-02].

Used when there is no API key, the budget is spent, the breaker is open, Claude errored or
refused, a guard failed, or the deadline passed. It never fails and never waits: the alert
ships immediately with it, and a later Claude result may patch the reason.
"""

from __future__ import annotations

from datetime import datetime

from newsengine.clock import Clock
from newsengine.models import ReasonStatus
from newsengine.summarise.base import (
    NO_NEWS_TEXT,
    SummaryArticle,
    SummaryConfidence,
    SummaryRequest,
    SummaryResult,
)
from newsengine.summarise.guard import truncate_words
from newsengine.summarise.prompt import clean_text


def top_article(articles: tuple[SummaryArticle, ...] | list[SummaryArticle]) -> SummaryArticle:
    """Most outlets first, then most recent."""
    return max(articles, key=lambda a: (a.outlets, a.published_at))


class HeadlineFallbackSummariser:
    def __init__(self, *, max_words: int = 25, clock: Clock | None = None) -> None:
        self.max_words = max_words
        self._clock = clock

    def build(
        self, req: SummaryRequest, *, errors: tuple[str, ...] = (), now: datetime | None = None
    ) -> SummaryResult:
        """Synchronous: the caller can always get a reason without awaiting anything."""
        created = now or (self._clock.now() if self._clock else req.as_of)
        if not req.articles:
            return SummaryResult(
                reason=NO_NEWS_TEXT,
                status=ReasonStatus.UNSUMMARISED,
                created_at=created,
                errors=errors,
            )
        top = top_article(req.articles)
        headline = clean_text(top.title)
        reason = truncate_words(headline, self.max_words)
        return SummaryResult(
            reason=reason,
            cited_ids=(top.id,),
            catalyst_found=False,
            confidence=SummaryConfidence.LOW,
            status=ReasonStatus.UNSUMMARISED,
            created_at=created,
            errors=errors,
            trimmed=reason != headline,
        )

    async def summarise(self, req: SummaryRequest) -> SummaryResult:
        return self.build(req)
