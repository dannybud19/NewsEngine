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


_FIGURE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


def deal_numbers(title: str, snippet: str | None) -> tuple[str, ...] | None:
    """One literal expression or none. Any second figure, even a repeat, vetoes the join."""
    title = " ".join(title.split())
    # Strip only the matched parties and verb, never punctuation
    # or words inside the terms. Preserve digits in company names.
    parties = re.split(r"(?i: for |[,;] )", title, maxsplit=1)[0]
    if _DEAL.fullmatch(parties) and not _FIGURE.search(parties):
        title = title[len(parties) :].casefold().removeprefix(" for ").lstrip(",; ")
    expressions: list[str] = []
    for field in (title, snippet or ""):
        text = " ".join(field.casefold().split())
        text = _YEAR.sub("", text).removesuffix(".").strip()
        figures = _FIGURE.findall(text)
        if not figures:
            continue
        if len(figures) > 1 or expressions:
            return None
        expressions.append(text.removeprefix("the offer is "))
    return tuple(expressions)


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
