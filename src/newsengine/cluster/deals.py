"""Additional positive evidence for O-64(c), never used by classification."""

from __future__ import annotations

import re

from newsengine.taxonomy import EventType

# Match the entire headline. Neither an object fragment before a comma
# nor the first word of a longer name can establish identity.
_NAME = r"[A-Z][\w&-]*(?::\w+)?(?: [A-Z][\w&-]*){0,2}"
_DEAL = re.compile(
    rf"(?P<left>{_NAME}) "
    r"(?i:(?:agrees? to |to )?(?:(?:acquire|buy)s?|(?P<passive>be (?:acquired|bought) by))) "
    rf"(?P<right>{_NAME})"
    r"(?i: for (?:[a-z]{2,3} ?)?[$€£¥₹]?\s*\d+(?:,\d{3})*(?:\.\d+)?"
    r"(?: ?(?:thousand|million|billion|trillion|mn|bn|tn|[kmbt]))?"
    r"(?: (?:cents?|dollars?|euros?|pounds?|pence|yen|[a-z]{3}))?"
    r"(?:(?: per | a |/)(?:share|unit|ads))?)?"
    r"(?i:[,;] (?:closes? (?:in|by) (?:19|20|21)\d{2}|"
    r"shares (?:rose|fell) \d+(?:\.\d+)? ?(?:%|percent)))?\.?"
)


# Remove only unambiguous non-prices. In particular a four-digit
# amount, even one in the range of modern years, is still a possible bid.
_YEAR = re.compile(
    r"\b(?:in|by|until|through|during|before|after|early|late|mid|"
    r"january|february|march|april|may|june|july|august|september|october|"
    r"november|december)\s+(?:19|20|21)\d{2}"
    r"(?=$|[.,;:!?](?!\d)|\s+(?:and|or|if|pending|subject|following|after|before)\b)"
)


# Keep unknown currency and unit words verbatim. Split at sentence and
# offer boundaries, never between a number and its unit. Ambiguous extra
# wording can decline a join but cannot equate two different units.
# "of" alone is not a boundary: keep the basis of "90% of net asset value".
_BOUNDARY = re.compile(
    r"[;:!?]|(?<!\b[a-z])\.(?!\d)|,(?!\d)|\b(?:for|is|was|at|worth|offers?|bid|valued|"
    r"and|or|after|before|with|from|to|on|will|would|premium|deal)(?: of)?\b"
)


_FIGURE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


def deal_numbers(title: str, snippet: str | None) -> set[str] | None:
    """Keep literal terms. None means that one phrase contains several figures."""
    expressions = set()
    for text in (title, snippet or ""):
        normalized = " ".join(text.casefold().split())
        prices = _YEAR.sub(";", normalized)
        for phrase in _BOUNDARY.split(prices):
            figures = _FIGURE.findall(phrase)
            if len(figures) > 1:
                return None
            if figures:
                expressions.add(phrase.strip())
    return expressions


def company_ids(aliases: dict[str, list[str]]) -> dict[str, str]:
    """The first alias is the configured company. Others can be products or people."""
    names = {}
    for ticker, values in aliases.items():
        names[ticker.lower()] = ticker
        if values:
            company = re.sub(r",? (?:inc|corp|corporation)\.?$", "", values[0].lower())
            names[company.removesuffix(".com")] = ticker
        if ticker == "GOOGL":
            names.update({s.lower(): ticker for s in values if s.lower() in {"goog", "google"}})
    return names


def deal_side(
    title: str, ticker: str, role: EventType, names: dict[str, str]
) -> tuple[str, bool] | None:
    """Exact other party and voice, only when the watched party fits its existing role."""
    match = _DEAL.fullmatch(" ".join(title.split()))
    if not match:
        return None
    passive = bool(match["passive"])
    left, right = match["left"].lower(), match["right"].lower()
    buyer, target = (right, left) if passive else (left, right)
    own, other = (buyer, target) if role is EventType.MA_ACQUIRER else (target, buyer)
    if names.get(own) != ticker or names.get(other) == ticker:
        return None
    # A multiword object could equally be a product or shares. Require
    # a configured identity for that case. Compare an unknown single
    # name literally on the opposite side of the active/passive pair.
    if other not in names and " " in other:
        return None
    return names.get(other, other), passive
