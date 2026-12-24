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

The four critical types (they may interrupt before the price moves) are not plain word lists.
Each one also asks **whose** news it is: the watched company must be the one that guides, that
loses its CEO, that a government acts on, or that is being bought. The answer is yes, no
("Microsoft to buy Nvidia chips" is no takeover of Nvidia) or doubt. Doubt, like a denial
("Apple denies ..."), keeps the event type and sets a flag, ``about_other`` or ``denial``; the
scorer then sends the story to the digest instead of interrupting [O-83]. Without ``aliases``
nobody is watching, so the wording alone decides.

No LLM classifier in the MVP (O-27). Event types come only from ``taxonomy`` (O-23).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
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
DENIAL_FLAG: Final[str] = "denial"  # somebody says it is not so
# may be another company's event, or only the background of this company's story
ABOUT_OTHER_FLAG: Final[str] = "about_other"
DOUBT_FLAGS: Final[frozenset[str]] = frozenset({DENIAL_FLAG, ABOUT_OTHER_FLAG})
# Only with the second opinion on [O-96]: every article of the story's type has it
RAISED_FLAG: Final[str] = "claude_raised"
QUESTIONED_FLAG: Final[str] = "claude_questioned"  # no interrupt at a flat price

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
    # features: "How US chip rules affect Nvidia", "Will Alphabet raise its outlook? Five ..."
    r"^how\b",
    r"^(?:will|can|is|are|should|could|does|do|has|did|who|why)\b[^?]*\?",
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
            r"\btakes? over as\b",
            r"\bto succeed\b",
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
            r"\bsells? .{0,25}\bbonds\b",
            r"\braises \$",
        ),
    ),
    (
        _E.ANALYST,
        _rx(
            r"(?<!\bto )\bupgrade[sd]?\b",
            r"\bdowngrade[sd]?\b",
            r"\binitiates? coverage\b",
            r"\bprice target\b",
            r"\boverweight\b",
            r"\bunderweight\b",
            r"\boutperform\b",
            r"\bunderperform\b",
            r"\banalysts?\b.{0,20}\b(?:cuts?|lowers?|raises?|trims?|lifts?|slash(?:es)?)\b",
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
_ORDER: Final[dict[EventType, int]] = {t: i for i, t in enumerate(EventType)}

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
    # wished for, threatened or drafted, not done
    r"\b(?:mulls?|threatens?|threatened|proposes?|drafts?)\b",
    r"\b(?:senators?|lawmakers?|critics|activists|unions?|groups?)\b.{0,20}"
    r"\b(?:urges?|push(?:es)?|calls?|press(?:es)?|asks?|wants?|seeks?)\b",
)
# ------------------------------------------------------------------ whose news is it

# Watched names that are products or units, not the company: the head of AWS is not the CEO of
# Amazon, and an offer for YouTube is not an offer for Alphabet.
_PRODUCT_NAMES: Final[frozenset[str]] = frozenset({"iphone", "azure", "aws", "youtube"})
_CORP_SUFFIX = re.compile(r",?\s+(?:inc|corporation|corp|co|ltd|plc)\.?$|\.com\b", re.I)

# "Nvidia supplier SK Hynix", "Nvidia-backed CoreWeave", "backed by Nvidia": the name only
# describes somebody else.
_DESCRIBES_AFTER = re.compile(
    r"(?:-(?:backed|owned|funded|supported|linked|rival|supplier|focused|based|powered)\b"
    r"|(?:'s)?(?:\s+(?:chip|key|top|major|biggest|largest|main|ai|cloud|server|longtime|parts?|"
    r"iphone|ipad|mac|gpu|warehouse|delivery|data[- ]cent(?:er|re)|"
    r"chipmaking|assembly|contract|display|memory|big|close|new|retail|logistics))*"
    r"\s+(?:suppliers?|partners?|customers?|clients?|rivals?|competitors?|backers?|investors?|"
    r"vendors?|assemblers?|contractors?|resellers?|distributors?|makers?|peers?)\b)",
    re.IGNORECASE,
)
_DESCRIBES_BEFORE = re.compile(
    r"(?:\b(?:backed|owned|funded|supplied|supported|used|led) by|"
    r"\b(?:rivals?|suppliers?|customers?|partners?|backers?|clients?|makers?) (?:of|to)|"
    r"\b(?:former|onetime|one-time|ex))[\s-]+$",
    re.IGNORECASE,
)
# A new clause may have a new subject ...
_CLAUSE = re.compile(
    r"[,;:]|\b(?:as|after|while|when|because|since|before|but|despite|amid|though)\b", re.I
)
# ... unless what follows still points back at the company.
_SAME_SUBJECT = re.compile(
    r"(?:(?:it|its|he|she|they|the|company|chipmaker|chip|maker|tech|giant|firm|group|"
    r"management|board|now|also|again|then|will|to|has|says?|sharply|unexpectedly|"
    # its own numbers: "as sales outlook tops estimates"
    r"revenues?|sales|profits?|earnings|income|margins?|growth|cloud|ai|azure|aws|ads?|"
    r"services|operating|quarterly|annual|full-year|(?:first|second|third|fourth)-quarter|"
    r"q[1-4]|on|over|weak|strong|soft|upbeat|downbeat)\s*)*",
    re.IGNORECASE,
)
# Names that share headlines with the watched five. Only used to notice that a sentence is
# about one of them; a missing name costs nothing but that hint.
_OTHERS = re.compile(
    r"\b(?:amd|intel|asml|tsmc|samsung|huawei|qualcomm|broadcom|micron|hynix|arm|"
    r"super ?micro|coreweave|dell|foxconn|oracle|meta|openai|anthropic|tesla|tiktok|bytedance|"
    r"tencent|alibaba|baidu|deepseek|smic|temu|shein|netflix|salesforce|walmart|spacex)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Who:
    """How one watched company and its leaders are named in a headline."""

    any_name: re.Pattern[str]  # the company, its products and its people
    firm: re.Pattern[str]  # the company only
    leader: re.Pattern[str] | None  # full names
    surname: re.Pattern[str] | None  # surnames, trusted only next to the company's name

    def mentions(self, text: str) -> list[re.Match[str]]:
        """Where the text names the company itself, not somebody described by it."""
        return [
            m
            for m in self.any_name.finditer(text)
            if not _DESCRIBES_AFTER.match(text, m.end())
            and not _DESCRIBES_BEFORE.search(text, 0, m.start())
        ]


def _names(names: Sequence[str], plural: bool = False) -> re.Pattern[str]:
    alts = "|".join(re.escape(n) for n in sorted(names, key=lambda n: (-len(n), n)))
    return re.compile(rf"(?<![\w-])(?:{alts}){'s?' if plural else ''}(?!\w)", re.IGNORECASE)


@lru_cache(maxsize=64)
def _watch(aliases: tuple[str, ...], executives: tuple[str, ...]) -> Who | None:
    names = {a.strip().lower() for a in aliases if a.strip()}
    if not names:
        return None
    names |= {_CORP_SUFFIX.sub("", n).strip() for n in names} - {""}
    people = {e.strip().lower() for e in executives if e.strip()}
    firm = names - people - _PRODUCT_NAMES
    return Who(
        any_name=_names(sorted(names | people), plural=True),
        firm=_names(sorted(firm or names)),
        leader=_names(sorted(people)) if people else None,
        surname=_names(sorted({p.split()[-1] for p in people})) if people else None,
    )


def watch(aliases: Sequence[str], executives: Sequence[str] = ()) -> Who | None:
    """None when there is no company to watch: then the wording alone decides."""
    return _watch(tuple(aliases), tuple(executives))


def _is_subject(text: str, start: int, who: Who) -> bool:
    """The watched company is what the words at ``start`` are said about: the last company
    named before them, with no new clause that has a subject of its own."""
    before = [m for m in who.mentions(text) if m.end() <= start]
    if not before:
        return False
    gap = text[before[-1].end() : start]
    if _OTHERS.search(gap):
        return False
    clauses = list(_CLAUSE.finditer(gap))
    return not clauses or _SAME_SUBJECT.fullmatch(gap[clauses[-1].end() :].strip()) is not None


# (type, may be another company's, where in the text)
_Hit = tuple[EventType, bool, int] | None


# ------------------------------------------------------------------ guidance

_METRIC: Final = r"(?:revenues?|sales|profits?|earnings|income|margins?|growth|costs?|loss(?:es)?)"
_QUAL: Final = (
    r"(?:(?:its|the|their|a|an|own|new|full[- ]year|annual|yearly|quarterly|fiscal|20\d\d|"
    r"(?:first|second|third|fourth|current|next|holiday|december|march|june|september)"
    r"(?:[- ]quarter)?|quarter|q[1-4]|h[12]|revenue|sales|profit|earnings|income|operating|gross|"
    r"net|margin|eps|growth|cloud|azure|aws|advertising|ad|services?|iphone|data[- ]cent(?:er|re)|"
    r"capex|spending|cost|financial|business|core|overall|long[- ]term|longer[- ]term|near[- ]term|"
    r"weak|weaker|soft|strong|stronger|light|upbeat|downbeat|gloomy|bullish|disappointing|tepid|"
    r"cautious|mixed|lacklust(?:er|re)|dim|lower|higher|rosy|conservative|earlier|prior|previous|initial)\s+)*"
)
# Outlook is also a Microsoft product.
_GUIDE: Final = (
    r"(?:guidance|forecasts?(?!\s+(?:accuracy|models?|tools?|apps?|systems?))|"
    r"outlook(?!\s+(?:apps?|calendar|updates?|e-?mails?|users?|add-?ins?|client|mobile|web|"
    r"inbox|features?|copilot|accounts?|for\s+(?:android|ios|ipad|iphone|mac|windows|web)))|"
    rf"{_METRIC}\s+(?:targets?|goals?|estimates?|projections?))"
)
_CMP: Final = (
    r"(?:quarter|(?:full|fiscal|next)[- ]year|q[1-4]|20\d\d|estimates?|expectations|"
    r"consensus|targets?|below|above|decline|fall|drop|short|slow\w*|street)"
)
_CAPEX: Final = r"(?:capex|capital (?:spending|expenditures?))"
_GUIDANCE = _rx(
    r"\b(?:cut(?:s|ting)?|rais(?:es?|ed|ing)|increas(?:es?|ed)|doubl(?:es?|ed)|lower(?:s|ed|ing)?|withdr(?:aws?|ew)|reaffirm(?:s|ed)?|"
    r"boost(?:s|ed)?|hik(?:es?|ed)|slash(?:es|ed)?|trim(?:s|med)?|ups|lift(?:s|ed)?|"
    r"maintain(?:s|ed)?|reiterat(?:es?|ed)|issu(?:es?|ed)|pull(?:s|ed)?|suspend(?:s|ed)?|"
    r"reduc(?:es?|ed)|scrap(?:s|ped)?|abandon(?:s|ed)?|drop(?:s|ped)?|bump(?:s|ed)?(?:\s+up)?|"
    rf"narrow(?:s|ed)?|revis(?:es?|ed)|keeps?|gives?|gave|offers?|provid(?:es?|ed))\s+{_QUAL}{_GUIDE}\b",
    r"\bleaves? (?:its )?(?:\w+ )?(?:guidance|outlook|forecast) unchanged\b",
    r"\bprofit warning\b",
    r"\bpreliminary (?:results|revenue)\b",
    r"\b(?:weak|soft|light|downbeat|upbeat|gloomy|disappointing|tepid|dour|strong|bullish)\s+"
    rf"{_QUAL}{_GUIDE}\b",
    r"\b(?:guidance|outlook|forecasts?)\s+(?:disappoint|miss|trail|underwhelm|fall|top|beat|"
    r"exceed|below|above|spook|dent)\w*\b",
    r"\b(?:guidance|outlook|forecast)\b.{0,25}\bdisappoint(?:s|ed)?\b",
    r"\bwarn(?:s|ed|ing)?\b(?!.{0,60}\b(?:hack|phish|scam|flaw|vulnerab|malware|fake|counterfeit|"
    r"fraud)\w*).{0,60}\b(?:revenues?|profits?|sales|earnings|margins?|guidance|outlook|"
    r"shortfall|demand|spending|costs?)\b",
    r"(?<!\bthat )\bforecasts? .{0,40}\b(?:revenue|sales|profit|earnings|growth|margins?)\b",
    rf"\bforecasts? .{{0,40}}\b{_CAPEX}\b",
    # how much it will spend is guidance too: "$180 billion spending plan for 2026"
    r"\$[\d.,]+\s*(?:billion|trillion|bn|tn|b|t)\b.{0,20}\b(?:spending|capex)\s+"
    r"(?:plans?|targets?|budget|vow|pledge)\b",
    r"\bto spend (?:a |up to |about |over |more than )?(?:record )?\$[\d.,]+"
    r".{0,25}\b(?:this|next) (?:fiscal )?(?:quarter|year)\b",
    rf"\bsees\b.{{0,30}}\b{_CAPEX}\b",
    # money it tells investors it will lose: "to record $5.5B charge"
    r"\b(?:faces?|records?|takes?|books?|expects?|flags?|warns? of)\b.{0,20}\$[\d.,]+.{0,35}"
    r"\b(?:charge|hit|write-?(?:down|off)|impairment)\b"
    r"(?!.{0,25}\b(?:fines?|settlement|lawsuit|ruling|verdict)\b)",
    r"\bwrites? (?:off|down)\b.{0,20}\$[\d.,]+",
    r"\b(?:sets?|unveils?|gives?)\b.{0,30}\b(?:revenue|sales|profit|capex) (?:target|goal)\b",
    # "says tariffs to add $900 million in costs in Q3"
    r"\b(?:to|will|could) (?:add|cost|shave|knock|wipe)\b"
    rf"(?=.{{0,40}}\b(?:{_METRIC}|million|billion)\b)(?=.{{0,70}}\b(?:quarter|q[1-4]|year)\b)",
    rf"\b{_METRIC}\s+(?:will|to)\s+(?:decelerate|slow|shrink|weaken|moderate|cool)\b",
    rf"\b(?:expects?|projects?|predicts?|anticipates?)\b(?=.{{0,80}}\b{_METRIC}\b)"
    rf"(?=.{{0,90}}\b{_CMP}\b)",
    rf"\bsees\b(?=.{{0,60}}\b{_METRIC}\b)(?=.{{0,80}}\b(?:quarter|holiday|q[1-4]|estimates?|"
    r"expectations|below|above)\b)",
    r"\bguid(?:es?|ed|ing)\s+(?:to|for|above|below|higher|lower|toward)\b",
    rf"\bguid(?:es|ed)\s+{_QUAL}{_METRIC}\b",
    rf"\b{_METRIC}\s+(?:\w+\s+){{0,2}}?(?:will|to|would)\s+(?:\w+\s+){{0,2}}?(?:miss|fall|decline|"
    rf"drop|come in|be)\b.{{0,40}}\b(?:{_GUIDE}|targets?|expectations|estimates|quarter|year)\b",
)
_FROM = re.compile(r"(?:\s+\w+){0,2}?\s+(?:from|by|at|for)\s+(?:\w+\s+)?", re.IGNORECASE)


def _guidance(text: str, who: Who | None) -> _Hit:
    hits = list(_GUIDANCE.finditer(text))
    if not hits:
        return None
    if who is None:
        return _E.GUIDANCE, False, hits[0].start()
    named = {m.start() for m in who.mentions(text)}
    for m in hits:
        # or after it: "profit warning from Apple", "weak forecast by Amazon"
        after = _FROM.match(text, m.end())
        if _is_subject(text, m.start(), who) or (after is not None and after.end() in named):
            return _E.GUIDANCE, False, m.start()
    return _E.GUIDANCE, True, hits[0].start()


# ------------------------------------------------------------------ government action

_GOV: Final = (
    r"\b(?:us|usa|u\.s\.|united states|america|china|chinese|beijing|washington|eu|european union|"
    r"brussels|governments?|regulators?|commerce department|white house|trump|president|congress|"
    r"senate|pentagon|fcc|faa|itc|trade (?:agency|commission)|state|india|russia|kremlin|japan|"
    r"south korea|germany|france|italy|spain|uk|britain|turkey|indonesia|iran|brazil|taiwan|"
    r"netherlands|australia|canada|vietnam|malaysia|saudi arabia|uae)\b"
)
_CONTROLS: Final = (
    r"(?:tariffs?|dut(?:y|ies)|bans?|curbs?|restrictions?|lev(?:y|ies)|embargo|"
    r"export (?:controls?|rules?|limits?|licen[cs]es?|licen[cs]ing)|"
    r"licen[cs]e (?:rules?|requirements?)|licen[cs]ing (?:rules?|requirements?))"
)
_STOP: Final = (
    r"(?:stop|halt|cancel|shun|avoid|remove|pause|not to|cease|drop|reject|turn away|refrain|"
    r"block|suspend|ditch|phase out)"
)
_GOV_ACT: Final = (
    r"(?:ban(?:s|ned|ning)?|bar(?:s|red|ring)|block(?:s|ed|ing)?|halt(?:s|ed)?|"
    r"restrict(?:s|ed)?|"
    r"curb(?:s|ed)?\b.{0,40}\b(?:exports?|sales?|imports?|shipments?|access|purchases?)|prohibit(?:s|ed)?|outlaw(?:s|ed)?|revok(?:es|ed)|"
    r"suspend(?:s|ed)|ground(?:s|ed)|fr(?:eezes|oze)|"
    r"tighten(?:s|ed)?\b.{0,30}\b(?:imports?|exports?|checks?|screws|grip)|"
    r"licen[cs]es\b.{0,40}\b(?:to (?:sell|ship|export)|exports?|sales?)|"
    r"clear(?:s|ed) (?:the )?way for .{0,40}\b(?:exports?|sales?|shipments?)|"
    rf"(?:orders?|ordered|tells?|told|instruct(?:s|ed)?|urg(?:es?|ed)|directs?|directed|asks?|"
    rf"asked|warns?|warned|advis(?:es?|ed)|press(?:es|ed)?|discourag(?:es?|ed))\b.{{0,60}}\b{_STOP}|"
    r"(?:warns?|warned) .{0,40}\bagainst (?:buying|using)|"
    rf"(?:impos|slap|put|rais|hik|set|hit|announc|add|exempt|spar|end|lift|eas|remov|scrap|unveil|"
    rf"extend|delay|paus|expand|widen|tighten|order|revok|loosen|relax|introduc)\w*\b.{{0,60}}"
    rf"\b{_CONTROLS}|"
    r"(?:clear(?:s|ed)?|allow(?:s|ed)?|permits?|lets?) .{0,40}\bto (?:sell|ship|export|resume)|"
    r"(?:approv(?:es|ed)|grant(?:s|ed)|issu(?:es|ed)|denies|denied) .{0,40}"
    r"\b(?:exports?|licen[cs]es?|chip sales))\b"
)
_WORD: Final = r"(?!(?:as|after|while|when|amid|despite|before|but)\b)[\w&.'%-]+"
_GOV_ACTIVE = _rx(rf"{_GOV}(?P<gap>(?:'s)?(?:\s+{_WORD}){{0,5}}?)\s+{_GOV_ACT}")
_GOV_PASSIVE = _rx(
    r"\b(?:told|ordered|barred|banned|blocked|prohibited|forced|allowed|cleared|granted)\b"
    rf".{{0,30}}\b(?:by|in|from)\b.{{0,15}}{_GOV}"
)
_GOV_NOUN = _rx(
    r"\bexport (?:ban|curb|control|restriction|limit|licen[cs]e|rule)s?\b",
    rf"{_GOV}.{{0,15}}\b(?:approval|permission|green[- ]?light|clearance|go-ahead)\b.{{0,20}}"
    r"\b(?:sell|ship|export|resume|sales?|exports?)\b",
    rf"{_GOV}.{{0,60}}\bnot (?:permitted|allowed)\b",
    r"\bcrack(?:s|ed|ing)? down on\b.{0,30}\bexports?\b",
    r"\b(?:cut|share|\d+%) of\b.{0,40}\bsales (?:to|in) china\b",
    r"\b(?:chip|import|sales) bans?\b",
    rf"{_GOV}.{{0,40}}\bban(?:s|ned|ning)?\b",
    rf"\bban (?:on|in|by|from)\b.{{0,40}}{_GOV}",
    r"\bban on\b",
    r"\bsanction(?:s|ed)?\b",
    r"\bblocks? (?:the )?(?:sale|deal|merger|acquisition)\b",
    r"\bnational security\b",
    r"\bentity list\b",
    r"\bforced to (?:sell|divest)\b",
)
# A court is not the government: those stay MAJOR_LEGAL.
_JUDICIAL = re.compile(r"\b(?:judges?|courts?|jury|doj|ftc|justice|antitrust|tribunal)\b", re.I)
_LATER = re.compile(r"\b(?:as|after|while|when)\b", re.IGNORECASE)
_UNHURT = re.compile(r"\b(?:unaffected|unscathed|unhurt|steady)\b", re.IGNORECASE)


# In "Nvidia CEO visits Beijing after US bars chip sales" the action is old news. In "Nvidia
# shares sink after US bars chip sales" it is the news: only the market's answer is newer.
_BACKGROUND = re.compile(r"\b(?:as|after|amid|despite|since|following)\b", re.IGNORECASE)
_REACTION = re.compile(
    r"\b(?:shares?|stock|falls?|fell|drops?|slumps?|sinks?|slides?|plunges?|tumbles?|slips?|"
    r"rises?|rose|jumps?|soars?|surges?|rall(?:y|ies)|gains?|climbs?|loses?|halts?|pauses?|stops?|"
    r"names?|named|appoints?|taps|interim|successor)\b",
    re.IGNORECASE,
)


_LISTED = re.compile(r",\s*(?:[\w&.-]+\s+){0,2}[\w&.-]+(?:,|\s+and\b)", re.IGNORECASE)


def _next_comma(text: str, start: int) -> int:
    """The comma that ends the clause; the ones inside "Intel, AMD and Microsoft" do not."""
    at = text.find(",", start)
    while at >= 0 and _LISTED.match(text, at):
        at = text.find(",", at + 1)
    return at


def _is_background(text: str, start: int) -> bool:
    lead = _BACKGROUND.search(text, 0, start)
    return lead is not None and _REACTION.search(text, 0, lead.start()) is None


def _own_ban(text: str, m: re.Match[str], who: Who) -> bool:
    """ "YouTube expands ban on Russian state media": the company does the banning."""
    named = [n for n in who.mentions(text) if n.end() <= m.start()]
    return (
        bool(named)
        and re.fullmatch(
            r"\s+(?:\w+\s+)?(?:expands?|imposes?|lifts?|widens?|extends?|announces?|adds?|issues?|"
            r"introduces?|ends?)(?:\s+\w+)?\s*",
            text[named[-1].end() : m.start()],
            re.IGNORECASE,
        )
        is not None
    )


def _gov_action(text: str, who: Who | None) -> _Hit:
    hits: list[re.Match[str]] = []
    for m in _GOV_ACTIVE.finditer(text):
        gap = m.group("gap")
        # "China's Apple bans staff ...": the company between actor and verb is the actor
        if _JUDICIAL.search(gap) or (who is not None and who.any_name.search(gap)):
            continue
        hits.append(m)
    for rx in (_GOV_PASSIVE, _GOV_NOUN):
        hits += [
            m
            for m in rx.finditer(text)
            if not _JUDICIAL.search(m.group()) and not (who is not None and _own_ban(text, m, who))
        ]
    if not hits:
        return None
    if who is None:
        return _E.GOV_ACTION, False, min(m.start() for m in hits)
    ours = who.mentions(text)
    for m in hits:
        later = _LATER.search(text, m.end())
        end = later.start() if later else len(text)
        named = [n for n in ours if n.start() < end]
        if not named or _UNHURT.search(text) or _is_background(text, m.start()):
            continue
        # another company in the same sentence takes the action, ours only watches
        earlier = list(_LATER.finditer(text, 0, m.start()))
        begin = earlier[-1].end() if earlier else 0
        comma = _next_comma(text, m.end())
        clause_end = min(end, comma) if comma >= 0 else end
        if any(begin <= n.start() < clause_end for n in named) or not _OTHERS.search(
            text, begin, clause_end
        ):
            return _E.GOV_ACTION, False, m.start()
    return _E.GOV_ACTION, True, hits[0].start()


# ------------------------------------------------------------------ an executive leaves

_TOP_ROLE: Final = (
    r"(?:ceo|cfo|coo|chief executive|chief financial|finance chief|chief operating|"
    r"chair(?:man|woman)|boss)\b(?:\s+officer\b)?"
)
_PLACES: Final = (
    r"(?:china|beijing|shanghai|taiwan|taipei|japan|tokyo|india|europe|washington|korea|seoul|"
    r"asia|davos|london|vacation|holiday)"
)
_MONTH: Final = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"
)
# "leaves", "exits" and "quits" only count when no other object follows: people leave Beijing,
# leave guidance unchanged and exit meetings.
_NO_OBJECT: Final = (
    r"(?=\s*(?:$|[,;:.!?)\u2013\u2014-]|(?:as|after|amid|following|by|next|effective|over|"
    r"abruptly|unexpectedly|suddenly|immediately|with immediate|"
    r"to (?:join|lead|run|start|head|take|pursue|focus|become)|in (?:an?|"
    + _MONTH
    + r"|20\d\d|shock|surprise|abrupt|sudden|early|"
    r"late)|at (?:the )?end|for (?!(?:\w+ )?" + _PLACES + r")|"
    r"(?:the |his |her |its |their )?(?:role|post|job|position|helm|company|firm|board|"
    r"chipmaker|top job)|(?:hours|days|weeks|months|years))\b|FIRM))"
)
_GO: Final = r"(?:leav(?:e|es|ing)|left|depart(?:s|ed|ing)?|exit(?:s|ed|ing)?|quit(?:s|ting)?)"
_OUT: Final = (
    r"(?:resign(?:s|ed|ing)?|step(?:s|ped|ping)? (?:down|aside)|ousted|sacked|"
    r"fired(?!\s+(?:back|up|off))|(?:dismissed|removed|replaced)(?=\s+(?:as|by|after|from)\b)|"
    r"retir(?:e|es|ed|ing)|dies|died|medical leave|leave of absence|parts? ways|out (?:as|at)|"
    r"to exit|(?:to )?hands? (?:over )?(?:the )?reins)"
)
# "Huang's resignation", "CEO departure"; but not "Jassy announces departure of an AI manager"
_OUT_NOUN: Final = r"(?:transition|resignation|departure|exit|ouster|retirement|death)\b(?! of\b)"
_NOUN_GAP = re.compile(
    r"(?:'s?)?\s+(?:(?:announces?|surprise|sudden|abrupt|shock|planned|his|her|their)\s+)*", re.I
)
_NOT_EXIT = re.compile(
    r"(?:\s+\w+){0,2}?\s+(?:guidance|outlook|forecasts?|rates?|targets?)\b", re.IGNORECASE
)
_BACK = _rx(
    r"\bsteps? down as interim\b",  # the caretaker hands back
    r"\b(?:returns?|returned|reinstat\w+|rehire\w*|reappoint\w*|back)\b.{0,30}\b(?:as|to)\b"
    rf".{{0,20}}\b{_TOP_ROLE}",
)
_PERSON_FIRST = _rx(rf"\b{_OUT}\b", rf"\b{_GO}\b{_NO_OBJECT}")
_ROLE_LAST = _rx(
    rf"\b(?:{_OUT}|{_GO})(?:\s+(?:as|from)\b|,).{{0,40}}?\b(?P<role>{_TOP_ROLE})",
    rf"\b(?:resignation|departure|exit|ouster|death|retirement) of\b.{{0,30}}?\b"
    rf"(?P<role2>{_TOP_ROLE})",
)
_GIVES_UP = _rx(
    r"\b(?:hands? (?:off|over)|cedes?|relinquish(?:es)?|gives? up|vacates?)\b.{0,20}?"
    rf"\b(?P<role>{_TOP_ROLE})"
)
_REMOVES: Final = r"\b(?<!to )(?:removes?|ousts?|fires|sacks|dismisses|replaces|loses)\s+"
_HEAD_OF = r"(?:\s+(?:chief|boss)\b(?!\s+\w+\s+officer))"


@lru_cache(maxsize=64)
def _exit_rx(who: Who) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """(somebody leaves, no other object), (the board removes somebody), for one company."""
    firm = who.firm.pattern
    go = _rx(rf"\b{_OUT}\b", rf"\b{_GO}\b{_NO_OBJECT}".replace("FIRM", firm))
    people = "|".join(p.pattern for p in (who.leader, who.surname) if p is not None)
    target = rf"(?:{people}|\b{_TOP_ROLE})" if people else rf"\b{_TOP_ROLE}"
    return go, _rx(rf"{_REMOVES}(?:\w+\s+){{0,3}}?(?P<who>{target})")


def _exec_exit(text: str, who: Who | None) -> _Hit:
    if _BACK.search(text):  # "Huang returns as Nvidia CEO": he is not leaving
        return _E.EXEC_CHANGE_PLANNED, False, 0
    go = _PERSON_FIRST if who is None else _exit_rx(who)[0]
    exits = [m for m in go.finditer(text) if not _NOT_EXIT.match(text, m.end())]
    roles = [m for m in re.finditer(rf"\b{_TOP_ROLE}", text, re.I) if not _was(text, m.start())]
    # who is leaving: (position, whose executive); True = ours
    people = [(m, who is None or _runs(text, m, who)) for m in roles]
    if who is not None:
        people += [(m, True) for m in _own_people(text, who)]
    found: list[bool] = []
    for p, ours in people:
        for x in exits:
            gap = text[p.end() : x.start()]
            if 0 <= x.start() - p.end() <= 40 and not _new_subject(gap):
                found.append(ours and not _is_background(text, x.start()))
        noun = _NOUN_GAP.match(text, p.end())
        if noun is not None and re.compile(_OUT_NOUN, re.I).match(text, noun.end()):
            found.append(ours and not _is_background(text, noun.end()))
        removed = None if who is None else _exit_rx(who)[1].search(text)
        if removed is not None and removed.start("who") <= p.start() < removed.end("who"):
            found.append(ours)
    for m in _ROLE_LAST.finditer(text):  # "Nadella stepping down as Microsoft chief executive"
        role = next(r for r in (m.group("role"), m.group("role2")) if r)
        at = m.end() - len(role)
        found += [
            ours or (who is not None and _is_ours(text, m.start(), at, who))
            for p, ours in people
            if p.start() == at
        ]
    for m in _GIVES_UP.finditer(text):
        found.append(who is None or _is_ours(text, m.start(), m.start("role"), who))
    if found:
        return _E.EXEC_EXIT, not any(found), 0
    if who is not None and _DIVISION_HEAD.search(text) and who.mentions(text):
        return _E.EXEC_CHANGE_PLANNED, False, 0
    return None


# The head of a division: news, but not the CEO or CFO.
_DIVISION_HEAD = _rx(
    r"(?<!former )\b(?:\w+ chief|chief (?!executive|financial|operating)\w+ officer|"
    r"(?:senior )?vice president|head of \w+)\b.{0,30}?"
    rf"(?:\b{_OUT}\b|\b{_GO}\b{_NO_OBJECT})"
)


_FORMER = re.compile(r"\b(?:former|ex|onetime)[\s-]+(?:[\w.]+\s+){0,2}$", re.IGNORECASE)


def _was(text: str, start: int) -> bool:
    """ "former Apple CEO": gone already."""
    return _FORMER.search(text[:start]) is not None


def _is_ours(text: str, verb: int, role: int, who: Who) -> bool:
    """ "Jeff Bezos, Amazon's founder, to step down as CEO": the company is named just before,
    and nobody else after."""
    before = [m for m in who.mentions(text) if m.end() <= verb and who.firm.fullmatch(m.group())]
    if not before or _OTHERS.search(text, before[-1].end(), role):
        return False
    gap = re.sub(r"^'s?|[,;:]", " ", text[before[-1].end() : verb])
    return len([w for w in gap.split() if w not in ("to", "will", "is")]) <= 2


_SPEAKS = re.compile(
    r"\b(?:says?|said|tells?|told|announces?|confirms?|thanks?|praises?|warns?|names?)\b", re.I
)


def _new_subject(gap: str) -> bool:
    spoke = _SPEAKS.search(gap)
    if spoke is not None:  # "Nadella says the AI chief is leaving"
        return _SAME_SUBJECT.fullmatch(gap[spoke.end() :].strip()) is None
    clauses = list(_CLAUSE.finditer(gap))
    if not clauses:
        return False
    rest = gap[clauses[-1].end() :].strip()
    return _SAME_SUBJECT.fullmatch(rest) is None


def _runs(text: str, role: re.Match[str], who: Who) -> bool:
    """The role belongs to the watched company: "Nvidia CEO", "CEO of Nvidia"."""
    after = re.compile(r"\s+(?:of|at)\s+(?:\w+\s+)?", re.I).match(text, role.end())
    if after is not None and who.firm.match(text, after.end()):
        return True
    before = [m for m in who.mentions(text) if m.end() <= role.start()]
    if not before or who.firm.fullmatch(before[-1].group()) is None:
        return False
    gap = text[before[-1].end() : role.start()]
    words = re.sub(r"^'s?", "", gap).split()
    return len(words) <= 3 and not _CLAUSE.search(gap) and not _OTHERS.search(gap)


def _own_people(text: str, who: Who) -> list[re.Match[str]]:
    out = [] if who.leader is None else list(who.leader.finditer(text))
    firm = [m for m in who.mentions(text) if who.firm.fullmatch(m.group())]
    if firm and who.surname is not None:
        out += list(who.surname.finditer(text))
    # "Google chief" and "Apple boss" are the CEO; "AWS chief" is not
    head = re.compile(_HEAD_OF, re.IGNORECASE)
    out += [h for m in firm if (h := head.match(text, m.end())) is not None]
    return [m for m in out if not _was(text, m.start())]


# ------------------------------------------------------------------ who buys whom

_TARGET_WORDS = _rx(
    r"\bagree[sd]? to be (?:acquired|bought|taken private)\b",
    r"\bto be (?:acquired|bought|taken private)\b",
    r"\b(?:takeover|buyout|acquisition) (?:target|approach|offer|bid|proposal)\b(?!\s+for\b)",
    r"\breceives? .{0,30}\b(?:bid|offer|takeover|buyout)\b",
    r"\bexplor(?:es|ing) (?:a )?sale of (?:the company|itself)\b",
    r"\bgo(?:es|ing)? private\b",
    r"\btak(?:e|es|ing) .{0,30}\bprivate\b",
)
_ACQUIRE_WORDS = _rx(
    r"\b(?:to|will|agrees? to|in talks to|plans to|set to|moves to|seeks to)\s+"
    r"(?:acquire|buy|purchase)\b(?!\s+back|\s*$)",
    r"\b(?:acquires|buys|purchases)\b(?!\s+back)",
    r"\bmerge(?:s|r)? with\b",
    r"\b(?:acquisition|purchase) of\b",
    r"\btakeover (?:of|bid|offer)\b",
    r"\bbuyout\b",
    r"\b(?:bids?|offers?) for\b",
)
# Active "X to acquire Y", passive "Y agrees to be acquired by X" [review #17].
_ACQUIRE_VERB = re.compile(
    r"\b(?:acquire|acquires|acquiring|buy|buys|buying|purchase|purchases|takeover of|"
    r"(?:takeover |buyout )?(?:bids?|offers?|approach) for|merge with|"
    r"(?:acquisition|purchase|buyout) of)\b(?!\s+back)",
    re.IGNORECASE,
)
_PASSIVE_BY = re.compile(
    r"\b(?:to be|being|was|is|be|agree[sd]? to be) (?:acquired|bought|taken private|taken over)"
    r"(?: by)?\b|\breceives? .{0,30}\b(?:bid|offer|takeover|buyout|approach)\b(?: from)?|"
    r"\b(?:takeover|buyout|acquisition) (?:target|approach|offer|bid|proposal)\b(?!\s+for\b)"
    r"(?:\s+from)?",
    re.IGNORECASE,
)
# Words that may stand between the verb and the company that is bought ...
_WHOLE = re.compile(
    r"\s+(?:(?:the|all|rest|of|out|control|rival|chipmaker|chip|tech|giant|iphone|maker|"
    r"software|search|e-commerce|cloud|parent)\s+)*",
    re.IGNORECASE,
)
# ... and what may follow it. "Nvidia chips", "Apple shares" and "Google's Chrome" are things.
_AND_NOTHING_MORE = re.compile(
    r"\s*(?:$|[,;:.!?(]|(?:for|in|at|as|after|outright|with|to|by|amid|despite|says?)\b)", re.I
)


def _buys_all(text: str, verb: re.Match[str], who: Who) -> bool:
    """What is bought is the watched company itself, not its chips, shares or a unit."""
    gap = _WHOLE.match(text, verb.end())
    own = who.firm.match(text, gap.end()) if gap is not None else None
    if own is not None and (gap := re.compile(r" (?:parent|owner) ", re.I).match(text, own.end())):
        own = who.firm.match(text, gap.end())  # "Google parent Alphabet"
    return own is not None and _AND_NOTHING_MORE.match(text, own.end()) is not None


def _describes(text: str, verb: re.Match[str], who: Who) -> bool:
    """What is bought is a company described by the watched one: "to buy Nvidia chip
    supplier", "to acquire a rival of Nvidia"."""
    own = next((m for m in who.firm.finditer(text, verb.end())), None)
    if own is None or len(text[verb.end() : own.start()].split()) > 3:
        return False
    return (
        _DESCRIBES_AFTER.match(text, own.end()) is not None
        and not text[verb.end() : own.start()].strip()
    ) or re.fullmatch(
        r"\s+(?:an?|the)\s+(?:rival|supplier|competitor|partner|customer) (?:of|to)\s+",
        text[verb.end() : own.start()],
        re.IGNORECASE,
    ) is not None


def _deal(text: str, who: Who | None) -> _Hit:
    role = _deal_role(text, who)
    return None if role is None else (*role, 0)


def _deal_role(text: str, who: Who | None) -> tuple[EventType, bool] | None:
    target = _TARGET_WORDS.search(text)
    if target is None and _ACQUIRE_WORDS.search(text) is None:
        return None
    if who is None:
        return (_E.TAKEOVER_TARGET if target else _E.MA_ACQUIRER), False
    private = re.search(rf"\btak(?:e|es|ing) {who.firm.pattern} private\b", text, re.I)
    if private is not None:
        return _E.TAKEOVER_TARGET, False
    passive = _PASSIVE_BY.search(text)
    if passive is not None:
        if _is_subject(text, passive.start(), who):
            return _E.TAKEOVER_TARGET, False
        ours = {m.start() for m in who.mentions(text)}
        after = [m.start() for m in who.any_name.finditer(text) if m.start() >= passive.end()]
        if after:  # "Activision agrees to be acquired by Microsoft"
            return _E.MA_ACQUIRER, ours.isdisjoint(after)
        if who.mentions(text[: passive.start()]):
            # "Microsoft buys Activision, the latest studio to be acquired": who is the target
            # is unclear, so it is digested, never pushed
            return _E.TAKEOVER_TARGET, True
    verbs = list(_ACQUIRE_VERB.finditer(text))
    if any(_buys_all(text, v, who) for v in verbs):
        return _E.TAKEOVER_TARGET, False
    if any(_is_subject(text, v.start(), who) for v in verbs):
        return _E.MA_ACQUIRER, False
    if any(_describes(text, v, who) for v in verbs):
        return _E.TAKEOVER_TARGET, True
    if verbs and any(m.start() >= verbs[0].end() for m in who.any_name.finditer(text)):
        return _E.BIG_DEAL, False  # its chips, its shares, one of its units
    return (_E.TAKEOVER_TARGET if target else _E.MA_ACQUIRER), True


# ------------------------------------------------------------------ denials

# "US denies Nvidia an export licence" refuses something; it is not a denial.
_DENIAL = _rx(
    r"\bden(?:y|ies|ied|ying)\b(?!.{0,40}\b(?:licen[cs]es?|permits?|permission|request|appeal|"
    r"motion|bid|access|entry|approval)\b)",
    r"\b(?:dismiss|reject|refut|rebut|debunk|disput|quash|play)\w*\s+(?:down\s+)?(?:\w+\s+){0,3}?"
    r"(?:reports?|rumou?rs?|claims?|speculation|talk)\b",
    r"\b(?:shoots?|knocks?|shuts?) down .{0,30}\b(?:reports?|rumou?rs?|claims?|speculation|talk)\b",
    r"\bnot (?:stepping down|resigning|leaving|quitting|retiring|in talks|for sale|planning|"
    r"going anywhere|considering|cutting|lowering|being (?:acquired|bought|replaced))\b",
    r"\b(?:no|not have) (?:plans?|intention|talks|truth)\b",
    r"\b(?:won't|will not) (?:step down|resign|leave|quit|sell itself|be (?:sold|acquired))\b",
    r"\b(?:calls?|called|says?|said|reports?|rumou?rs?|claims?)\b.{0,70}"
    r"\b(?:false|untrue|incorrect|inaccurate|wrong|baseless|unfounded)\b",
)


def is_denial(text: str) -> bool:
    """The headline says the event did not happen or is not planned [O-83]."""
    return _DENIAL.search(text) is not None


@dataclass(frozen=True, slots=True)
class Classification:
    event_type: EventType
    confidence: float
    rumour: bool = False
    second_type: EventType | None = None
    denial: bool = False
    about_other: bool = False
    raised: bool = False  # the type comes from Claude, not from the rules [O-96]
    questioned: bool = False  # Claude does not see a critical event in it [O-96]

    @property
    def doubts(self) -> tuple[str, ...]:
        """The flags that keep a story out of the interrupts [O-83]."""
        return tuple(
            f for f, on in ((DENIAL_FLAG, self.denial), (ABOUT_OTHER_FLAG, self.about_other)) if on
        )


def _found(text: str, who: Who | None) -> dict[EventType, bool]:
    """Every type the text matches -> True when it may be another company's event.
    Higher severity first; ties keep the order of ``EventType``."""
    found = {t: False for t, rx in _POSITIVE if rx.search(text)}
    at: dict[EventType, int] = {}
    for finder in (_deal, _gov_action, _guidance, _exec_exit):
        hit = finder(text, who)
        if hit is not None:
            found[hit[0]], at[hit[0]] = hit[1], hit[2]
    analyst = dict(_POSITIVE)[_E.ANALYST].search(text)
    if analyst is not None and (found.get(_E.GUIDANCE) or analyst.start() < at.get(_E.GUIDANCE, 0)):
        # "Analysts lower Microsoft estimates", "raises Nvidia price target, forecasts 40%
        # growth": the bank's forecast, not the company's
        del found[_E.GUIDANCE]
    if _E.ANALYST in found:
        found.pop(_E.MA_ACQUIRER, None)  # "HSBC upgrades Nvidia to buy"
    if _E.EXEC_EXIT in found and _PLANNED_RETIREMENT.search(text):
        found[_E.EXEC_CHANGE_PLANNED] = found.pop(_E.EXEC_EXIT)
    # Same severity: the one said first is the news, the other its reason ("Nvidia cuts revenue
    # forecast on China curbs").
    order = sorted(found, key=lambda t: (-SPEC[t].severity, at.get(t, 0), _ORDER[t]))
    return {t: found[t] for t in order}


def _plain(text: str) -> str:
    """Newsrooms print curly quotes; the patterns know only the straight one."""
    return text.translate({0x2018: "'", 0x2019: "'"}).strip()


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
    executives: Sequence[str] = (),
) -> Classification:
    """Classify a headline (and optional snippet) with the rules alone, for the watched
    company named by ``aliases`` and led by ``executives``."""
    head = _plain(headline)
    watched = watch(aliases, executives)
    # A headline that never names the company got here on other evidence (its own feed, the
    # provider's tag): it cannot say whose news it is, so its wording alone decides.
    who = watched if watched is not None and watched.any_name.search(head) else None
    conf_primary = PRIMARY_CONFIDENCE if primary else None
    forced = _negative(head)
    if forced is not None:
        return Classification(forced, conf_primary or HEADLINE_CONFIDENCE)
    found = _found(head, who)
    source_text = head
    confidence = HEADLINE_CONFIDENCE
    if not found and snippet:
        snip = _plain(snippet[:SNIPPET_CHARS])
        found = _found(snip, watched)
        source_text, confidence = snip, SNIPPET_CONFIDENCE
    if not found:
        if _PRICE_EXPLAINER_WEAK.search(head):
            return Classification(_E.PRICE_EXPLAINER, conf_primary or HEADLINE_CONFIDENCE)
        return Classification(_E.OTHER, conf_primary or NO_MATCH_CONFIDENCE)
    top, *rest = found
    second = rest[0] if rest else None
    if top is _E.EARNINGS and _EARNINGS_TO_OPINION.search(source_text):
        return Classification(_E.OPINION, conf_primary or confidence, second_type=_E.EARNINGS)
    denial = is_denial(source_text)
    if conf_primary is not None:
        return Classification(
            top, conf_primary, second_type=second, denial=denial, about_other=found[top]
        )
    rumour = bool(_HEDGE.search(source_text))
    if rumour:
        confidence *= HEDGE_FACTOR
    return Classification(
        top,
        round(confidence, 6),
        rumour=rumour,
        second_type=second,
        denial=denial,
        about_other=found[top],
    )


def is_primary_article(article: Article) -> bool:
    return article.source_kind in PRIMARY_SOURCE_KINDS


def classify(
    article: Article,
    primary: bool = False,
    *,
    aliases: Sequence[str] = (),
    executives: Sequence[str] = (),
) -> Classification:
    """Event type for one stored article (research 03 table 3.3).

    ``primary`` forces primary-source confidence (0.95); filings, company IR and PR wires get
    it anyway. ``aliases`` (names of one watched company) let the rules tell an acquirer from
    a target and this company's news from a supplier's; without them "X to acquire Y" reads as
    X acquiring. ``executives`` are the people whose exit counts without a job title.
    """
    primary = primary or is_primary_article(article)
    if article.source_kind is SourceKind.FILING and article.event_type is not None:
        return _classify_filing(article)
    return classify_text(
        article.title_norm,
        article.snippet,
        primary=primary,
        aliases=aliases,
        executives=executives,
    )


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
