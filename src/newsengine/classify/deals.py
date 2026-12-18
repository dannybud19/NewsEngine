"""Resolve one acquisition predicate and its two noun phrases [O-64(c)]."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from newsengine.news.normalise import normalise_title
from newsengine.taxonomy import EventType

# Match the whole verb group so the left edge bounds the subject. The right
# edge begins the object. Multiple predicates have no unambiguous pairing.
_BID = (
    r"(?:a )?(?:(?:\$\s*\d[\d,.]*(?:\s*[a-z]+)? )?(?:takeover|buyout) )?"
    r"(?:bids?|offers?|approach)"
)
_PREDICATE = re.compile(
    r"\b(?:(?:reportedly |is )?(?:in talks |agree[sd]? |plans? |expected |set |seeks? )?"
    r"(?:to |will )?)"
    r"(?:(?P<passive>(?:be |being |was |is )?(?:acquired|bought|taken over|taken private)"
    r"(?: by|(?P<agentless>$))"
    rf"|(?P<received>receives? {_BID})(?: from|$))"
    r"|(?:acquires?|buys?|purchases?)(?! back)"
    rf"|(?:makes? )?{_BID} for"
    r"|merges? with|acquisition of|takeover of|buyout of)\b",
    re.I,
)
# A descriptive noun introduces the name in apposition. It is never itself
# the name, nor is any part of the description preceding it.
_DESCRIPTOR = re.compile(r"\b(?:rival|competitor|challenger|startup|maker)\b,?\s*", re.I)
_SUFFIX = re.compile(r",?\s+(?:inc|corp|corporation|ltd|plc|llc)\.?$", re.I)
_NAME = re.compile(r"(?=[\w&.:-]*[A-Z])[\w&.:-]+")
_TERMS = re.compile(r"\s+(?:in|for|from|at|with|under)\s+")


def company_name(name: str) -> str:
    """Strip legal suffixes from configured and reported names, retaining case."""
    return _SUFFIX.sub("", name.strip(" ,."))


@dataclass(frozen=True)
class Party:
    name: str
    short: str | None = None

    def matches(self, other: Party) -> bool:
        return self.name == other.name or self.name == other.short or self.short == other.name


def _party(phrase: str, own: set[str], *, subject: bool) -> Party | None:
    phrase = phrase.strip(" ,.")
    if not subject:
        # A prepositional adjunct follows the object. Its contents (price,
        # consideration, valuation, etc.) are irrelevant to its identity.
        phrase = _TERMS.split(phrase, maxsplit=1)[0]
    descriptor = _DESCRIPTOR.search(phrase)
    if descriptor:
        # No scanning across clauses or jumping from a named party into
        # an unrelated description in the tail.
        if "," in phrase[: descriptor.start()] or _DESCRIPTOR.search(phrase, descriptor.end()):
            return None
        description = phrase[: descriptor.start()].split()
        phrase = phrase[descriptor.end() :]
        # Only a product name before "maker" can itself be a phrase.
        # Otherwise a complex prefix may contain a second actor.
        if len(description) > 1 and not descriptor[0].lower().startswith("maker"):
            return None
    name = phrase.strip(" ,.")
    if not subject:
        name = name.partition(",")[0]
    name = company_name(name)
    if not name:
        return None
    if name.lower() in own:
        return Party(name.lower())
    words = name.split()
    if not all(_NAME.fullmatch(word) for word in words):
        return None
    if descriptor and len(words) > 1:
        # Title-cased prose after an unnamed descriptor is indistinguishable
        # from a proper name. Require a bounded subject or a stylised brand.
        if len(words) != 2:
            return None
        if not name.isupper():
            if not (subject and descriptor[0].islower()):
                return None
            # Allow an abbreviated report of a named apposition, retaining
            # the complete name when comparing two expanded subjects.
            return Party(name.lower(), words[0].lower())
    return Party(name.lower())


def deal(text: str, aliases: Iterable[str]) -> tuple[EventType | None, Party | None]:
    """Return a role only for an exact company name in a party slot.

    An identified buyer need not have a named target. In that case there
    is no counterparty evidence for either a merge or a conflict.
    """
    headline, _ = normalise_title(text, preserve_case=True)
    predicates = list(_PREDICATE.finditer(headline))
    # An agentless passive inside an apposition can describe the object
    # of the main verb. A second named acquisition remains ambiguous.
    if len(predicates) == 2 and predicates[1]["agentless"] is not None:
        between = headline[predicates[0].end() : predicates[1].start()]
        if re.search(r", (?:a|an|the) ", between, re.I):
            predicates.pop()
    if len(predicates) != 1:
        return None, None
    verb = predicates[0]
    own = {alias.lower() for alias in aliases}
    left = _party(headline[: verb.start()], own, subject=True)
    obj = headline[verb.end() :]
    # An offer's recipient is not its target when the bid has its own object.
    # Only a monetary consideration is unambiguous after "for".
    if verb["received"] and re.search(r"\bfor (?!\$\s*\d)", obj, re.I):
        return None, None
    right = _party(obj, own, subject=False)
    buyer, target = (right, left) if verb["passive"] else (left, right)
    buying = buyer is not None and buyer.name in own
    selling = target is not None and target.name in own
    if buying == selling:
        return None, None
    if buying:
        return EventType.MA_ACQUIRER, target
    return EventType.TAKEOVER_TARGET, buyer
