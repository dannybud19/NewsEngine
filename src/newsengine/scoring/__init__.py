"""Scoring and alert gates (ARCH 10): the decision table and the gate state machine.

P6a built the price rows, all gates, the split guard and gate-state rebuild; P6b added the news
score (``score``), the news rows of the same ``Decider`` and the enrichment trigger.
"""

from newsengine.scoring.candidates import AlertCandidate
from newsengine.scoring.decide import Decider
from newsengine.scoring.enrich import EnrichmentTrigger
from newsengine.scoring.gates import AlertGates, GateResult
from newsengine.scoring.score import (
    is_critical,
    is_enrichment_candidate,
    is_heavy,
    judge,
    news_score,
    novelty,
)
from newsengine.scoring.split_guard import SplitGuard

__all__ = [
    "AlertCandidate",
    "AlertGates",
    "Decider",
    "EnrichmentTrigger",
    "GateResult",
    "SplitGuard",
    "is_critical",
    "is_enrichment_candidate",
    "is_heavy",
    "judge",
    "news_score",
    "novelty",
]
