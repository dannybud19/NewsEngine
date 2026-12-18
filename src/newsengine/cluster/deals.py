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
    rf"(?P<right>{_NAME})(?i: for \$[\d,.]+(?: ?(?:million|billion|trillion|[mbt])| a share)?)?\.?"
)


# Price evidence may have any currency prefix or suffix, or none. Keep
# digits even in an otherwise unrecognised format: a mismatch is enough
# to decline an optional deal join.
_NUMBER = re.compile(
    r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?:(thousand|million|billion|trillion|mn|bn|tn|[kmbt])\b)?",
    re.I,
)


def deal_numbers(title: str, snippet: str | None) -> set[tuple[str, str]]:
    return {
        (digits.replace(",", ""), magnitude.lower())
        for text in (title, snippet or "")
        for digits, magnitude in _NUMBER.findall(text)
    }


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
    match = _DEAL.fullmatch(title)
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
