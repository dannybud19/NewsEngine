"""Regex rule classifier (ARCH 9.4) [D-07, O-23, O-27, O-34, research 03 s3.3].

Order of work for one article:

1. Primary filings keep the type their 8-K item or form already mapped to through
   ``taxonomy`` (set by the EDGAR adapter). Two items are refined from wording: 5.02 with
   departure wording becomes ``EXEC_EXIT``; a catch-all item (7.01, 8.01) with a clear rule
   match (for example guidance wording) takes that type.
2. Negative patterns run first on the headline and force ``OPINION`` (listicles, previews,
   questions, law-firm "investor alert" releases) or ``PRICE_EXPLAINER`` ("why X stock is
   down").
3. Positive patterns on the headline (confidence 0.85), else on the first 300 chars of the
   snippet (0.6). When several types match, the higher severity wins and the runner-up is
   returned as ``second_type``.
4. Hedge words ("reportedly", "in talks", "considering", "could", "sources say") multiply the
   confidence by 0.7 and set ``rumour``.
5. Primary sources (filings, company IR, PR wires) set confidence 0.95 whatever the wording.

No LLM classifier in the MVP (O-27). Event types come only from ``taxonomy`` (O-23).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from newsengine.models import Article
from newsengine.taxonomy import (
    PRIMARY_CONFIDENCE,
    PRIMARY_SOURCE_KINDS,
    SPEC,
    EventType,
    SourceKind,
)

HEADLINE_CONFIDENCE: Final[float] = 0.85
SNIPPET_CONFIDENCE: Final[float] = 0.6
HEDGE_FACTOR: Final[float] = 0.7
NO_MATCH_CONFIDENCE: Final[float] = 0.5  # OTHER when nothing matched
SNIPPET_CHARS: Final[int] = 300
RUMOUR_FLAG: Final[str] = "rumour"

_E = EventType


def _rx(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in parts), re.IGNORECASE)


# ------------------------------------------------------------------ negative patterns

_OPINION = _rx(
    r"\bshould you\b",
    r"\bis it time to\b",
    r"\breasons? to (?:buy|sell|own|avoid)\b",
    r"\bstocks? to (?:buy|watch|own|avoid)\b",
    r"\b(?:price )?predictions?\b",
    r"\bbetter buy\b",
    r"\bbuy the dip\b",
    r"\btop picks?\b",
    r"\bmillionaire\b",
    r"\bpreview\b",
    r"\bwhat to (?:expect|watch)\b",
    # law-firm "investor alert" releases (research 03 LEGAL_MINOR negative)
    r"\binvestors? who (?:lost|purchased|bought)\b",
    r"\bshareholder alert\b",
    r"\binvestor alert\b",
    r"\bdeadline (?:reminder|alert)\b",
    r"\blaw firm\b",
    r"\bon behalf of (?:investors|shareholders)\b",
)
_PRICE_EXPLAINER_FORCED = _rx(
    r"^(?:here'?s )?why\b.{0,60}\b(?:stock|shares)\b",
    r"\bmarket (?:wrap|update|movers)\b",
)
_PRICE_EXPLAINER_WEAK = _rx(
    r"\b(?:stock|shares)\b.{0,15}\b(?:jump|soar|surge|slide|sink|tumble|fall|rise|drop|"
    r"climb|gain|plunge|rall(?:y|ies)|slump|sl(?:i|u)mp|rebound|dip|slip|spike)(?:s|ed|ing)?\b",
)
_EARNINGS_TO_OPINION = _rx(r"\bahead of\b", r"\bbefore\b.{0,20}\b(?:earnings|results)\b")

# ------------------------------------------------------------------ positive patterns

_POSITIVE: Final[tuple[tuple[EventType, re.Pattern[str]], ...]] = (
    (
        _E.TAKEOVER_TARGET,
        _rx(
            r"\bagree[sd]? to be (?:acquired|bought|taken private)\b",
            r"\bto be (?:acquired|bought|taken private) by\b",
            r"\btakeover (?:target|approach)\b",
            r"\breceives? .{0,30}\b(?:bid|offer|takeover|buyout)\b",
            r"\bexplor(?:es|ing) (?:a )?sale of (?:the company|itself)\b",
            r"\bgo(?:es|ing)? private\b",
        ),
    ),
    (
        _E.GOV_ACTION,
        _rx(
            r"\bexport (?:ban|curb|control|restriction|limit|license)s?\b",
            # a ban needs a government actor or a ban on products/trade, so "Apple bans
            # employees from using ChatGPT" is not a government action [review #17]
            r"\b(?:us|u\.s\.|china|chinese|beijing|washington|eu|european union|government|"
            r"regulators?|commerce department|white house|fcc|india|russia|congress|state)\b"
            r".{0,40}\bban(?:s|ned|ning)?\b",
            r"\bban(?:s|ned|ning)?\b.{0,40}\b(?:exports?|imports?|sales?|use|devices?|chips?|"
            r"products?|iphones?|apps?)\b",
            r"\bban on\b",
            r"\bsanction(?:s|ed)?\b",
            r"\bblocks? (?:the )?(?:sale|deal|merger|acquisition)\b",
            r"\bnational security\b",
            r"\bentity list\b",
            r"\bforced to (?:sell|divest)\b",
        ),
    ),
    (
        _E.GUIDANCE,
        _rx(
            r"\b(?:cuts?|raises?|lowers?|withdraws?|reaffirms?|boosts?|hikes?|slashes|trims?|"
            r"ups|lifts?|maintains?|reiterates?|issues?|pulls?|suspends?)\s+"
            r"(?:its\s+|full[- ]year\s+|annual\s+|quarterly\s+|fiscal(?:\s+\d{4})?\s+|"
            r"\d{4}\s+|(?:first|second|third|fourth)[- ]quarter\s+|q[1-4]\s+)*"
            r"(?:guidance|outlook|forecasts?)\b",
            r"\bleaves? (?:its )?(?:\w+ )?(?:guidance|outlook|forecast) unchanged\b",
            r"\bprofit warning\b",
            r"\bpreliminary (?:results|revenue)\b",
            r"\bwarns\b",
            r"\bforecasts? .{0,40}\b(?:revenue|sales|profit|earnings)\b",
        ),
    ),
    (
        _E.EXEC_EXIT,
        _rx(
            r"\b(?:ceo|cfo|coo|chief executive|chief financial|chief operating|chairman)\b"
            r".{0,40}\b(?:resign\w*|steps? down|stepping down|step down|depart\w*|ousted|fired|"
            r"exits?|leaves?|leaving|retir\w+|dies|died|death|medical leave|quits?)\b"
            r"(?!\s+(?:its\s+|the\s+)?(?:\w+\s+)?(?:guidance|outlook|forecasts?|rates?|"
            r"targets?|unchanged|door|open|room))",
            r"\b(?:resign\w*|steps? down|stepping down|step down|depart\w*|ousted|fired|exits?|"
            r"leaves?|leaving|retir\w+|quits?)\b.{0,40}\b(?:ceo|cfo|coo|chief executive|"
            r"chief financial|chief operating|chairman)\b",
        ),
    ),
    (
        _E.EARNINGS,
        _rx(
            r"\b(?:q[1-4]|(?:first|second|third|fourth)[- ]quarter|quarterly|fiscal|annual|"
            r"full[- ]year)\s+(?:results|earnings|profit|revenue|sales|eps)\b",
            r"\b(?:beats?|miss(?:es|ed)?|tops?|topped|exceeds?|exceeded|surpass(?:es|ed)?)\b"
            r".{0,30}\b(?:estimates|expectations|forecasts|consensus)\b",
            r"\beps\b",
            r"\breports? .{0,25}\b(?:revenue|earnings|profit|results|sales)\b",
            r"\b(?:earnings|results) (?:beat|miss|top)\b",
        ),
    ),
    (
        _E.MAJOR_LEGAL,
        _rx(
            r"\bjudge\b",
            r"\bcourt\b",
            r"\bjury\b",
            r"\bruling\b",
            r"\brules? (?:that|against|in favou?r)\b",
            r"\bverdict\b",
            r"\bsettle[sd]?\b",
            r"\bsettlement\b",
            r"\bfine[sd]?\b",
            r"\bdoj\b",
            r"\bjustice department\b",
            r"\bftc\b",
            r"\bsec charges\b",
            r"\beuropean commission\b",
            r"\bantitrust\b",
        ),
    ),
    (
        _E.MA_ACQUIRER,
        _rx(
            r"\b(?:to|will|agrees? to|in talks to|plans to|set to|moves to|seeks to)\s+"
            r"(?:acquire|buy|purchase)\b(?!\s+back)",
            r"\b(?:acquires|buys|purchases)\b(?!\s+back)",
            r"\bmerge(?:s|r)? with\b",
            r"\bacquisition of\b",
            r"\btakeover (?:of|bid|offer)\b",
            r"\bbuyout\b",
            r"\b(?:bids?|offers?) for\b",
        ),
    ),
    (
        _E.SECURITY_INCIDENT,
        _rx(
            r"\bdata breach\b",
            r"\bbreach(?:ed)?\b",
            r"\bhack(?:ed|ers?)?\b",
            r"\bcyber ?attack\b",
            r"\boutages?\b",
            r"\brecall(?:s|ed)?\b",
            r"\bvulnerabilit(?:y|ies)\b",
            r"\bdefects?\b",
            r"\bransomware\b",
        ),
    ),
    (
        _E.EXEC_CHANGE_PLANNED,
        _rx(
            r"\b(?:names?|named|appoints?|appointed|hires?|hired|taps?|tapped)\b.{0,30}"
            r"\b(?:ceo|cfo|coo|chief|president|board|director|chairman)\b",
            r"\bsuccession\b",
            r"\bsuccessor\b",
        ),
    ),
    (
        _E.BIG_DEAL,
        _rx(
            r"\bpartnership\b",
            r"\bpartners? with\b",
            r"\bcontract\b",
            r"\bdeal with\b",
            r"\bagreement with\b",
            r"\bmulti-?year\b",
            r"\bsigns? .{0,40}\b(?:deal|agreement|contract)\b",
            r"\bto invest\b",
            r"\binvests?\b",
            r"\bstake in\b",
            r"\borders? (?:for|from|worth)\b",
        ),
    ),
    (
        _E.CAPITAL_ACTION,
        _rx(
            r"\bbuybacks?\b",
            r"\bbuys? back\b",
            r"\brepurchases?\b",
            r"\bdividends?\b",
            r"\b(?:stock|share|reverse) split\b",
            r"\b(?:bond|debt|share|stock) (?:sale|offering|issue)\b",
            r"\braises \$",
        ),
    ),
    (
        _E.ANALYST,
        _rx(
            r"\bupgrade[sd]?\b",
            r"\bdowngrade[sd]?\b",
            r"\binitiates? coverage\b",
            r"\bprice target\b",
            r"\boverweight\b",
            r"\bunderweight\b",
            r"\boutperform\b",
            r"\bunderperform\b",
        ),
    ),
    (
        _E.PRODUCT,
        _rx(
            r"\blaunch(?:es|ed)?\b",
            r"\bunveil(?:s|ed)?\b",
            r"\bannounces? new\b",
            r"\bintroduces?\b",
            r"\bkeynote\b",
            r"\breleases?\b",
            r"\bdebuts?\b",
            r"\brolls? out\b",
        ),
    ),
    (
        _E.LEGAL_MINOR,
        _rx(
            r"\bclass action\b",
            r"\blawsuits?\b",
            r"\bsues?\b",
            r"\bsued\b",
            r"\bpatent (?:suit|infringement)\b",
            r"\binvestigation (?:into|of)\b",
            r"\bprobe\b",
        ),
    ),
    (
        _E.INSIDER,
        _rx(
            r"\bform 4\b",
            r"\binsider (?:selling|sale|sales|buying|buy|purchase)s?\b",
            r"\b(?:sells?|sold|buys?|bought) .{0,25}\bshares\b",
        ),
    ),
)
_ORDER: Final[dict[EventType, int]] = {t: i for i, (t, _) in enumerate(_POSITIVE)}

# "retire" with a date well ahead is a planned change, not an exit (research 03 s3.3).
_PLANNED_RETIREMENT = _rx(
    r"\bretir\w+\b.{0,30}\b(?:in|by|at the end of|next) (?:20\d\d|next year|year[- ]end|"
    r"fiscal 20\d\d)\b",
    r"\bplans? to retire\b",
)
_HEDGE = _rx(
    r"\breportedly\b",
    r"\breports?\b(?= that\b)",
    r"\bin talks\b",
    r"\bconsider(?:s|ing)\b",
    r"\bweighs?\b",
    r"\bweighing\b",
    r"\bcould\b",
    r"(?<!\bin )\bmay\b(?!\s+\d)",  # not the month ("in May", "May 5")
    r"\bmight\b",
    r"\bsources? (?:say|said)\b",
    r"\bpeople familiar\b",
    r"\brumou?r(?:s|ed)?\b",
    r"\bexplor(?:es|ing)\b",
)
# Who is buying whom, for the watched company of one ticker [review #17]:
# active "X to acquire Y" / "X makes takeover offer for Y": X acquires, Y is the target;
# passive "Y agrees to be acquired by X" / "Y receives bid from X": Y is the target.
_ACQUIRE_VERB = re.compile(
    r"\b(?:acquire|acquires|acquiring|buy|buys|buying|purchase|purchases|takeover of|"
    r"(?:takeover |buyout )?(?:bids?|offers?|approach) for|merge with|acquisition of|buyout of)\b"
    r"(?!\s+back)",
    re.IGNORECASE,
)
_PASSIVE_BY = re.compile(
    r"\b(?:to be|being|was|is|be|agree[sd]? to be) (?:acquired|bought|taken private|taken over)"
    r"(?: by)?\b|\breceives? .{0,30}\b(?:bid|offer|takeover|buyout|approach)\b(?: from)?",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Classification:
    event_type: EventType
    confidence: float
    rumour: bool = False
    second_type: EventType | None = None


def _matches(text: str) -> list[EventType]:
    found = [t for t, rx in _POSITIVE if rx.search(text)]
    # higher severity first; ties keep table order
    return sorted(found, key=lambda t: (-SPEC[t].severity, _ORDER[t]))


def _named(s: str, aliases: Sequence[str]) -> bool:
    return any(re.search(rf"\b{re.escape(a.lower())}\b", s.lower()) for a in aliases if a)


def deal_role(text: str, aliases: Sequence[str]) -> EventType | None:
    """TAKEOVER_TARGET or MA_ACQUIRER for the company named by ``aliases``, None when the
    text does not say (or no aliases are given)."""
    if not aliases:
        return None
    for rx, before_role, after_role in (
        (_PASSIVE_BY, _E.TAKEOVER_TARGET, _E.MA_ACQUIRER),
        (_ACQUIRE_VERB, _E.MA_ACQUIRER, _E.TAKEOVER_TARGET),
    ):
        m = rx.search(text)
        if m is None:
            continue
        before, after = text[: m.start()], text[m.end() :]
        if _named(before, aliases):
            return before_role
        if _named(after, aliases):
            return after_role
    return None


def _sorted(found: Sequence[EventType]) -> list[EventType]:
    return sorted(dict.fromkeys(found), key=lambda t: (-SPEC[t].severity, _ORDER[t]))


def _refine(found: list[EventType], text: str, aliases: Sequence[str]) -> list[EventType]:
    deal = {_E.MA_ACQUIRER, _E.TAKEOVER_TARGET}
    if deal & set(found):
        role = deal_role(text, aliases)
        if role is not None:
            found = _sorted([role if t in deal else t for t in found])
    if _E.EXEC_EXIT in found and _PLANNED_RETIREMENT.search(text):
        found = _sorted([_E.EXEC_CHANGE_PLANNED if t is _E.EXEC_EXIT else t for t in found])
    return found


def _negative(headline: str) -> EventType | None:
    if _OPINION.search(headline) or headline.rstrip().endswith("?"):
        return _E.OPINION
    if _PRICE_EXPLAINER_FORCED.search(headline):
        return _E.PRICE_EXPLAINER
    return None


def classify_text(
    headline: str,
    snippet: str | None = None,
    *,
    primary: bool = False,
    aliases: Sequence[str] = (),
) -> Classification:
    """Classify a headline (and optional snippet) with the rules alone."""
    head = headline.strip()
    conf_primary = PRIMARY_CONFIDENCE if primary else None
    forced = _negative(head)
    if forced is not None:
        return Classification(forced, conf_primary or HEADLINE_CONFIDENCE)
    found = _refine(_matches(head), head, aliases)
    source_text = head
    confidence = HEADLINE_CONFIDENCE
    if not found and snippet:
        snip = snippet[:SNIPPET_CHARS]
        found = _refine(_matches(snip), snip, aliases)
        source_text, confidence = snip, SNIPPET_CONFIDENCE
    if not found:
        if _PRICE_EXPLAINER_WEAK.search(head):
            return Classification(_E.PRICE_EXPLAINER, conf_primary or HEADLINE_CONFIDENCE)
        return Classification(_E.OTHER, conf_primary or NO_MATCH_CONFIDENCE)
    top = found[0]
    second = found[1] if len(found) > 1 else None
    if top is _E.EARNINGS and _EARNINGS_TO_OPINION.search(source_text):
        return Classification(_E.OPINION, conf_primary or confidence, second_type=_E.EARNINGS)
    if conf_primary is not None:
        return Classification(top, conf_primary, rumour=False, second_type=second)
    rumour = bool(_HEDGE.search(source_text))
    if rumour:
        confidence *= HEDGE_FACTOR
    return Classification(top, round(confidence, 6), rumour=rumour, second_type=second)


def is_primary_article(article: Article) -> bool:
    return article.source_kind in PRIMARY_SOURCE_KINDS


def classify(
    article: Article, primary: bool = False, *, aliases: Sequence[str] = ()
) -> Classification:
    """Event type for one stored article (research 03 table 3.3).

    ``primary`` forces primary-source confidence (0.95); filings, company IR and PR wires get
    it anyway. ``aliases`` (company names for the article's tickers) let the rules tell an
    acquirer from a target; without them "X to acquire Y" reads as X acquiring.
    """
    primary = primary or is_primary_article(article)
    if article.source_kind is SourceKind.FILING and article.event_type is not None:
        return _classify_filing(article)
    return classify_text(article.title_norm, article.snippet, primary=primary, aliases=aliases)


def _classify_filing(article: Article) -> Classification:
    """8-K items already mapped through ``taxonomy``; wording refines two of them [O-34]."""
    base = article.event_type
    assert base is not None
    rules = classify_text(article.title_norm, article.snippet, primary=True)
    if base is _E.EXEC_CHANGE_PLANNED and rules.event_type is _E.EXEC_EXIT:
        return Classification(_E.EXEC_EXIT, PRIMARY_CONFIDENCE, second_type=base)
    if SPEC[base].generic and not SPEC[rules.event_type].generic:
        return Classification(rules.event_type, PRIMARY_CONFIDENCE, second_type=base)
    return Classification(base, PRIMARY_CONFIDENCE)
