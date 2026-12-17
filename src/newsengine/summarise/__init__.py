"""Summariser: the one-line "why it's moving" reason (ARCH 11) [D-13, O-02, O-03, O-28].

Claude only explains; numbers come from code. Everything degrades to the headline fallback,
so a missing key, a spent budget or an outage never blocks an alert (D-02).
"""

from newsengine.summarise.base import (
    NO_CATALYST_TEXT,
    NO_NEWS_TEXT,
    GuardFailure,
    SpendCapReached,
    Summariser,
    SummariserAuthError,
    SummariserBadRequest,
    SummariserError,
    SummariserRefused,
    SummariserTransient,
    SummaryArticle,
    SummaryConfidence,
    SummaryRequest,
    SummaryResult,
    Usage,
    story_version,
)
from newsengine.summarise.budget import BudgetGuard
from newsengine.summarise.cache import CachedSummariser, SummaryCache
from newsengine.summarise.claude import ClaudeSummariser
from newsengine.summarise.fake import FakeSummariser
from newsengine.summarise.fallback import HeadlineFallbackSummariser
from newsengine.summarise.service import SummaryService, build_summary_service

__all__ = [
    "NO_CATALYST_TEXT",
    "NO_NEWS_TEXT",
    "BudgetGuard",
    "CachedSummariser",
    "ClaudeSummariser",
    "FakeSummariser",
    "GuardFailure",
    "HeadlineFallbackSummariser",
    "SpendCapReached",
    "Summariser",
    "SummariserAuthError",
    "SummariserBadRequest",
    "SummariserError",
    "SummariserRefused",
    "SummariserTransient",
    "SummaryArticle",
    "SummaryCache",
    "SummaryConfidence",
    "SummaryRequest",
    "SummaryResult",
    "SummaryService",
    "Usage",
    "build_summary_service",
    "story_version",
]
