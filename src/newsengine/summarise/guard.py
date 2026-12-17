"""Post-validation of every summariser response, real or fake (research 07 section 5, ARCH 11).

:func:`validate_and_build` turns the model's raw JSON into a :class:`SummaryResult` or raises
:class:`GuardFailure` naming the failed check, so the caller falls back to the headline.

- JSON must parse into :class:`SummaryJSON`, else ``GuardFailure("malformed")``.
- Cited ids (short ``a1`` or real ids) must exist; unknown ids are dropped. None left while
  ``catalyst_found`` is true: ``GuardFailure("unknown_cited_id")`` (or ``"no_citation"``).
- ``catalyst_found=False``: reason normalised to the fixed no-catalyst text.
- Over ``max_words`` (25) words: ``trimmed=True``; over 30 words: cut to <= 30 plus "...".
- Every number in ``reason`` must appear in a cited title or snippet (normalised), else
  ``GuardFailure("numbers_mismatch")``.
- Reason says "falls" while the move is up (or the reverse): kept, ``confidence=low``,
  error ``direction_mismatch``.
"""

from __future__ import annotations

import math
import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, ValidationError

from newsengine.models import ReasonStatus
from newsengine.summarise.base import (
    NO_CATALYST_TEXT,
    GuardFailure,
    SummaryConfidence,
    SummaryRequest,
    SummaryResult,
    Usage,
    created_now,
)
from newsengine.summarise.prompt import short_ids

HARD_WORDS = 30


class SummaryJSON(BaseModel):
    """The wire schema as a Pydantic model (shared by the real and fake paths)."""

    model_config = ConfigDict(extra="forbid")

    reason: str
    cited_ids: list[str]
    catalyst_found: bool
    confidence: SummaryConfidence


# ------------------------------------------------------------------ numbers

_MULT: dict[str, float] = {
    "%": 1.0,
    "percent": 1.0,
    "per cent": 1.0,
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "mn": 1e6,
    "million": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "billion": 1e9,
    "t": 1e12,
    "tn": 1e12,
    "trillion": 1e12,
}
_NUMBER = re.compile(
    r"(?<![\w.])\$?(?P<num>\d+(?:,\d{3})*(?:\.\d+)?|\d+)"
    r"(?:\s*(?P<unit>%|per cent\b|percent\b|trillion\b|billion\b|million\b|thousand\b"
    r"|tn\b|bn\b|mn\b|[kmbt]\b))?",
    re.IGNORECASE,
)


def number_values(text: str) -> list[float]:
    """Every number in ``text`` as a value: commas and ``$`` stripped, trailing zeros
    irrelevant, magnitude words applied. ``"$4.0B"`` and ``"$4 billion"`` both give 4e9;
    ``"1,200"`` and ``"1200"`` both give 1200. Digits glued to letters (``Q3``) are skipped."""
    values: list[float] = []
    for m in _NUMBER.finditer(text):
        raw = m.group("num").replace(",", "")
        unit = (m.group("unit") or "").lower()
        values.append(float(raw) * _MULT.get(unit, 1.0))
    return values


def _same(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)


# ------------------------------------------------------------------ words and direction

_DOWN = re.compile(
    r"\b(fall|falls|fell|drop|drops|dropped|plunge|plunges|plunged|slide|slides|slid|sink|"
    r"sinks|sank|tumble|tumbles|tumbled|slump|slumps|slumped|decline|declines|declined)\b",
    re.IGNORECASE,
)
_UP = re.compile(
    r"\b(rise|rises|rose|jump|jumps|jumped|surge|surges|surged|soar|soars|soared|climb|climbs|"
    r"climbed|rally|rallies|rallied)\b",
    re.IGNORECASE,
)


def word_count(text: str) -> int:
    return len(text.split())


def truncate_words(text: str, limit: int = HARD_WORDS) -> str:
    """Cut to at most ``limit`` words, at a sentence end if one leaves >= 10 words, else at a
    word boundary with "..." appended."""
    words = text.split()
    if len(words) <= limit:
        return text
    head = words[:limit]
    for i in range(len(head) - 1, 9, -1):
        if head[i].endswith((".", "!", "?")):
            return " ".join(head[: i + 1])
    return " ".join(head).rstrip(",;:-") + "..."


# ------------------------------------------------------------------ main entry


def validate_and_build(
    req: SummaryRequest,
    raw_json: str,
    usage: Usage | None = None,
    *,
    model: str = "",
    created_at: datetime | None = None,
    max_words: int = 25,
) -> SummaryResult:
    """Run every guard on ``raw_json`` and build the result, or raise :class:`GuardFailure`."""
    try:
        raw = SummaryJSON.model_validate_json(raw_json)
    except ValidationError as exc:
        raise GuardFailure("malformed", usage=usage) from exc

    errors: list[str] = []
    usage = usage or Usage()
    by_short = short_ids(req.articles)
    real_ids = set(by_short.values())

    if not raw.catalyst_found:
        if raw.reason.strip() != NO_CATALYST_TEXT:
            errors.append("no_catalyst_normalised")
        return SummaryResult(
            reason=NO_CATALYST_TEXT,
            cited_ids=(),
            catalyst_found=False,
            confidence=SummaryConfidence.LOW,
            status=ReasonStatus.NO_CATALYST,
            model=model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=usage.cost_usd,
            created_at=created_now(req, created_at),
            errors=tuple(errors),
        )

    cited: list[str] = []
    for cid in raw.cited_ids:
        real = by_short.get(cid.strip(), cid.strip() if cid.strip() in real_ids else None)
        if real is None:
            errors.append(f"unknown_cited_id:{cid}")
        elif real not in cited:
            cited.append(real)
    if not cited:
        reason = "unknown_cited_id" if raw.cited_ids else "no_citation"
        raise GuardFailure(reason, usage=usage)

    reason = " ".join(raw.reason.split())
    if not reason:
        raise GuardFailure("empty_reason", usage=usage)

    sources = " ".join(f"{a.title} {a.snippet or ''}" for a in req.articles if a.id in set(cited))
    source_values = number_values(sources)
    for value in number_values(reason):
        if not any(_same(value, s) for s in source_values):
            raise GuardFailure("numbers_mismatch", usage=usage)

    trimmed = False
    if word_count(reason) > max_words:
        trimmed = True
        errors.append("over_word_limit")
        reason = truncate_words(reason, HARD_WORDS)

    confidence = raw.confidence
    if req.move_pct is not None and req.move_pct != 0:
        wrong = _DOWN if req.move_pct > 0 else _UP
        if wrong.search(reason):
            errors.append("direction_mismatch")
            confidence = SummaryConfidence.LOW

    return SummaryResult(
        reason=reason,
        cited_ids=tuple(cited),
        catalyst_found=True,
        confidence=confidence,
        status=ReasonStatus.SUMMARISED,
        model=model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=usage.cost_usd,
        created_at=created_now(req, created_at),
        errors=tuple(errors),
        trimmed=trimmed,
    )
