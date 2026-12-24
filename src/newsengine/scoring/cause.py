"""What may be named as the cause of a move [O-80, O-81].

One place for the grade, for the choice between stories and for what is never quoted, read by
the Decider (which story a ladder step is attached to), the composer (the words) and the API
(the headline of a quiet stock). The sentences themselves are in ``newsengine.wording``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Protocol

from newsengine.classify.rules import DOUBT_FLAGS, QUESTIONED_FLAG
from newsengine.models import Cause, Corroboration
from newsengine.taxonomy import SPEC, EventType

_E = EventType

# A concrete event about the company. The other types say little (other), are routine
# (product, minor legal) or are talk about the stock.
NAMED_TYPES: Final = frozenset(
    {
        _E.TAKEOVER_TARGET,
        _E.GOV_ACTION,
        _E.GUIDANCE,
        _E.EXEC_EXIT,
        _E.EARNINGS,
        _E.MAJOR_LEGAL,
        _E.MA_ACQUIRER,
        _E.SECURITY_INCIDENT,
        _E.EXEC_CHANGE_PLANNED,
        _E.BIG_DEAL,
        _E.CAPITAL_ACTION,
        _E.ANALYST,
    }
)
NEVER_QUOTED: Final = frozenset({_E.OPINION, _E.PRICE_EXPLAINER, _E.INSIDER})
# Claude's doubt counts like the rules' own [O-96]
_DOUBT: Final = DOUBT_FLAGS | {QUESTIONED_FLAG}
_GRADE_RANK: Final = {Cause.NONE: 0, Cause.POSSIBLE: 1, Cause.LIKELY: 2}


class Gradable(Protocol):
    """A ``Story``, or the API's view of one."""

    @property
    def event_type(self) -> EventType: ...
    @property
    def corroboration(self) -> Corroboration: ...
    @property
    def last_seen(self) -> datetime: ...


def grade(story: Gradable) -> Cause:
    if story.event_type not in NAMED_TYPES:
        return Cause.NONE
    # a denial, news that may be another company's, or wording the rules are not sure of
    # [O-83]: at most possible, however many newsrooms carry it. getattr: the API's view of a
    # story has no flags
    doubt = bool(_DOUBT.intersection(getattr(story, "flags", ())))
    if story.corroboration is Corroboration.CONFIRMED and not doubt:
        return Cause.LIKELY
    return Cause.POSSIBLE


def quotable(story: Gradable) -> bool:
    """False for opinion, price explainers and Form 4: never shown beside a move."""
    return story.event_type not in NEVER_QUOTED


def better(new: Cause | None, old: Cause | None) -> bool:
    return _GRADE_RANK[new or Cause.NONE] > _GRADE_RANK[old or Cause.NONE]


def cause_order(story: Gradable, *, rejected: bool = False) -> tuple[int, int, datetime]:
    """Sort key, best last: the grade, then how severe the type is, then the newest.
    ``rejected``: Claude read the story and found no catalyst in it."""
    rank = 0 if rejected else _GRADE_RANK[grade(story)]
    return rank, SPEC[story.event_type].severity, story.last_seen
