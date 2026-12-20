"""Directly reported EPS and revenue evidence for digest rendering only."""

import re
from dataclasses import replace

from newsengine.cluster.guards import _MONEY, Features, hard_conflict, parse_money
from newsengine.taxonomy import EventType

# Keep amount labelling separate from evidence for an optional join.
# Multi-figure titles still use all their amounts in the ordinary guard.
_LABEL = r"(?P<eps>(?:adjusted |diluted )?eps)|(?P<revenue>revenue|(?:net )?sales)"
_BEFORE = re.compile(rf"\b(?:{_LABEL})(?: of)? $", re.I)
_AFTER = re.compile(rf"^ (?:in )?(?:{_LABEL}|(?P<share>a share))\b", re.I)


def parse_money_metrics(text: str) -> list[tuple[float, str]]:
    result = []
    for match in _MONEY.finditer(text):
        left, right = text[: match.start()], text[match.end() :]
        labels = {
            "revenue" if m["revenue"] else "eps"
            for m in (_BEFORE.search(left), _AFTER.match(right))
            if m
        }
        result.append((parse_money(match.group())[0], labels.pop() if len(labels) == 1 else ""))
    return result


# Match the whole result, including its context. An isolated label inside
# a longer clause cannot establish what the figure measures [O-64(d)].
_RESULT = re.compile(
    r"(?:(?:(?P<issuer>[A-Z][\w.-]*) )?(?:Q[1-4](?: earnings)?|quarterly earnings|earnings)"
    r"(?P<before> (?:beats?|tops?|miss(?:es)?) estimates)?(?:[:,] | as | ))?"
    r"(?:(?:adjusted |diluted )?EPS(?: of)? \$|\$ (?:adjusted |diluted )?EPS"
    r"|revenue(?: of)? \$|\$ (?:in )?revenue)"
    r"(?P<after> (?:beats?|tops?|miss(?:es)?) estimates|, revenue tops forecasts)?\.?",
    re.I,
)


def _reported_metric(text: str, label: str) -> tuple[str, str, str]:
    """Use only a single, directly reported amount and an unambiguous result."""
    match = _RESULT.fullmatch(_MONEY.sub("$", text))
    if not match:
        return "", "", ""
    directions = {
        "miss" if "miss" in phrase.lower() else "beat"
        for phrase in (match["before"], match["after"])
        if phrase
    }
    if len(directions) > 1:
        return "", "", ""
    return label, next(iter(directions), ""), (match["issuer"] or "").lower()


def reported_metric(text: str) -> tuple[str, str, str]:
    figures = parse_money_metrics(text)
    return _reported_metric(text, figures[0][1]) if len(figures) == 1 else ("", "", "")


def complementary(first: str, second: str, tolerance: float) -> bool:
    """Only a money conflict may be relaxed, and only for explicitly unlike metrics."""
    left, direction, _ = reported_metric(first)
    right, other, _ = reported_metric(second)
    if {left, right} != {"eps", "revenue"} or direction != other:
        return False
    a = Features.of_text(first, EventType.EARNINGS)
    b = Features.of_text(second, EventType.EARNINGS)
    return (
        hard_conflict(a, b, tolerance) == "money"
        and hard_conflict(replace(a, money=()), b, tolerance) is None
    )
