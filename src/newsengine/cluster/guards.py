"""Hard merge guards: "same company, different story" (research 04 s6) [O-17].

Any guard firing blocks a merge at layers 2 and 3, whatever the similarity:

| Guard        | Fires when                                                              |
|--------------|-------------------------------------------------------------------------|
| type         | both have non-generic event types and they differ                       |
| period       | both name quarters (or fiscal years) and the sets are disjoint          |
| money        | both name money amounts and no pair is within 5% ($490M == $0.49B)      |
| direction    | both are price-move style and the directions are opposite               |
| counterparty | both name a deal counterparty and they differ (Peloton vs iRobot)       |
| role         | executive news naming different roles (CEO vs CFO) [review #17]         |
| direction    | also guidance moving opposite ways (raises vs cuts) [review #17]        |
| roundup      | either side is a roundup (they never seed or join a story)              |

Percentages alone never conflict: outlets report "up 3%" and "up 4%" for the same move.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from newsengine.classify.deals import Party, deal
from newsengine.models import Article, Direction
from newsengine.news.outlets import ROUNDUP_FLAG
from newsengine.taxonomy import GENERIC_TYPES, ROUNDUP_MIN_TICKERS, EventType

DEFAULT_MONEY_TOLERANCE: Final[float] = 0.05

# ------------------------------------------------------------------ money

_UNITS: Final[dict[str, float]] = {
    "trillion": 1e12,
    "tn": 1e12,
    "t": 1e12,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "million": 1e6,
    "mln": 1e6,
    "mn": 1e6,
    "m": 1e6,
    "thousand": 1e3,
    "k": 1e3,
}
_MONEY = re.compile(
    r"(?:us)?\$\s?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s?(?P<unit>trillion|billion|million|thousand|mln|bn|tn|mn|[tbmk])\b)?",
    re.IGNORECASE,
)


# what a dollar figure in an earnings headline measures [O-64(d)]
_PER_SHARE = re.compile(
    r"\beps\b|\bearnings per share\b|\b(?:per|a)[ -]share\b|/share\b", re.IGNORECASE
)
_TOP_LINE = re.compile(r"\brevenues?\b|\bsales\b", re.IGNORECASE)
_METRICS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("eps", _PER_SHARE),
    ("revenue", _TOP_LINE),
)
# Bind a label only through a grammatical link to an amount. Free prose
# between them is context, not evidence of the quantity being reported.
_PREFIX_LINK = re.compile(
    r"(?:[:=]|of|at|is|are|was|were|hits?|total(?:s|ed)?|"
    r"(?:\w+\s+(?:\d+(?:\.\d+)?%\s+)?)?(?:to|(?P<source>from)))?",
    re.I,
)
_SUFFIX_LINK = re.compile(
    r"\s*(?:(?P<preposition>in|of)\s+)?(?:(?:adjusted|diluted|basic|non-gaap|gaap|net|total)\s+)*",
    re.I,
)
_RANGE_LINK = re.compile(r"\s*(?:to|-|vs\.?)\s*", re.I)


def _prefix_link(gap: str, *, transition: bool = False) -> bool:
    link = _PREFIX_LINK.fullmatch(gap)
    return bool(link and (transition or not link["source"]))


def _metric(
    before: str, after: str, *, has_previous: bool, has_next: bool, transition: bool
) -> str:
    """Bind a label to at most one amount. A prepositional suffix belongs
    to the previous amount even if a comparison with another amount follows.
    A bare label introducing a figure belongs to that next figure instead.
    """
    direct = set()
    linked = set()
    trailing = set()
    for name, pattern in _METRICS:
        for label in pattern.finditer(before):
            if has_previous and _quantity_suffix(before[: label.start()]):
                continue
            gap = before[label.end() :].strip()
            if not _prefix_link(gap, transition=transition):
                continue
            if not gap or gap in {":", "="}:
                direct.add(name)
            else:
                linked.add(name)
        for label in pattern.finditer(after):
            gap = after[: label.start()]
            if not _SUFFIX_LINK.fullmatch(gap):
                continue
            rest = after[label.end() :].strip()
            if has_next and not _quantity_suffix(gap) and _prefix_link(rest):
                continue
            if rest and rest[0].isalpha() and not gap.strip():
                trailing.add(name)
            else:
                direct.add(name)
    labels = direct or linked or trailing
    return labels.pop() if len(labels) == 1 else ""


def _quantity_suffix(gap: str) -> bool:
    link = _SUFFIX_LINK.fullmatch(gap)
    return bool(link and link["preposition"])


def _transition(before: str, between: str) -> str | None:
    """Return the optional metric inside a from/to comparison, or None
    for independent amounts. Only the destination reports a current value.
    """
    if not re.search(r"\bfrom\s*$", before, re.I):
        return None
    connector = re.search(r"\bto\s*$", between, re.I)
    if not connector:
        return None
    suffix = between[: connector.start()].rstrip()
    if not suffix:
        return ""
    for name, pattern in _METRICS:
        for label in pattern.finditer(suffix):
            if label.end() == len(suffix) and _SUFFIX_LINK.fullmatch(suffix[: label.start()]):
                return name
    return None


def parse_money_metrics(text: str) -> list[tuple[float, str]]:
    """Bind labels to dollar amounts or whole ranges within the headline."""
    amounts = list(_MONEY.finditer(text))
    out: list[tuple[float, str]] = []
    i = 0
    while i < len(amounts):
        start = i
        previous_end = amounts[i - 1].end() if i else 0
        before = text[previous_end : amounts[i].start()]
        i += 1
        # A hyphen binds the interval before any comparison between intervals.
        while i < len(amounts) and text[amounts[i - 1].end() : amounts[i].start()].strip() == "-":
            i += 1
        boundary = i
        interior = None
        if i < len(amounts):
            interior = _transition(before, text[amounts[i - 1].end() : amounts[i].start()])
            if interior is not None:
                i += 1
        while i < len(amounts) and _RANGE_LINK.fullmatch(
            text[amounts[i - 1].end() : amounts[i].start()]
        ):
            i += 1
        next_start = amounts[i].start() if i < len(amounts) else len(text)
        after = text[amounts[i - 1].end() : next_start]
        metric = _metric(
            before,
            after,
            has_previous=start > 0,
            has_next=i < len(amounts),
            transition=interior is not None,
        )
        # Two explicit labels describe independent metrics. A stated range
        # also keeps both endpoints. Only a change of the same metric has
        # historical values, which must never participate in comparisons.
        initial = interior or metric
        metric = metric or initial
        if (
            interior is not None
            and initial == metric
            and not re.search(r"\branges? from\s*$", before, re.I)
        ):
            initial = "historical"
        for index, amount in enumerate(amounts[start:i], start):
            value = float(amount["num"].replace(",", ""))
            unit = (amount["unit"] or "").lower()
            label = initial if index < boundary else metric
            out.append((round(value * _UNITS.get(unit, 1.0), 2), label))
    return out


def parse_money(text: str) -> list[float]:
    """Dollar amounts in ``text`` as floats: "$490M" == "$490 million" == "$0.49 billion"."""
    return [value for value, _ in parse_money_metrics(text)]


def _compare_money(
    a: Iterable[float],
    b: Iterable[float],
    tol: float,
    metrics_a: Sequence[str],
    metrics_b: Sequence[str],
    *,
    earnings: bool,
) -> bool | None:
    """True for a matching pair, False for a conflict, None without evidence."""
    xs, ys = list(a), list(b)
    ma = metrics_a if len(metrics_a) == len(xs) else [""] * len(xs)
    mb = metrics_b if len(metrics_b) == len(ys) else [""] * len(ys)
    result = None
    for x, kx in zip(xs, ma, strict=True):
        for y, ky in zip(ys, mb, strict=True):
            if "historical" in (kx, ky):
                continue
            if kx and ky:
                if kx != ky:
                    continue
            elif earnings:
                continue
            if money_match(x, y, tol):
                return True
            result = False
    return result


def money_conflict(
    a: Iterable[float],
    b: Iterable[float],
    tol: float = DEFAULT_MONEY_TOLERANCE,
    *,
    metrics_a: Sequence[str] = (),
    metrics_b: Sequence[str] = (),
) -> bool:
    """True when both sides name comparable amounts and no comparable pair is within ``tol``.

    ``metrics_*`` label each amount (parallel to ``a`` / ``b``). "EPS $0.81" against "revenue
    $35.1 billion" is one earnings report quoted two ways, not two events [O-64(d)]."""
    return _compare_money(a, b, tol, metrics_a, metrics_b, earnings=False) is False


def money_match(x: float, y: float, tol: float = DEFAULT_MONEY_TOLERANCE) -> bool:
    big = max(abs(x), abs(y))
    return big == 0 or abs(x - y) <= tol * big


# ------------------------------------------------------------------ fiscal periods

_ORDINAL: Final[dict[str, str]] = {"first": "Q1", "second": "Q2", "third": "Q3", "fourth": "Q4"}
_QUARTER = re.compile(
    r"\b(?:q(?P<q>[1-4])|(?P<ord>first|second|third|fourth)[- ]quarter|(?P<h>[12])q)\b",
    re.IGNORECASE,
)
_FISCAL_YEAR = re.compile(
    r"\b(?:fy|fiscal(?: year)?)\s?'?(?P<y>(?:20)?\d{2})\b|\bq[1-4]\s?(?:fy)?'?(?P<qy>20\d{2})\b",
    re.IGNORECASE,
)


def fiscal_periods(text: str) -> frozenset[str]:
    """Quarters ("Q3") and fiscal years ("FY2026") named in ``text``."""
    found: set[str] = set()
    for m in _QUARTER.finditer(text):
        if m.group("q"):
            found.add(f"Q{m.group('q')}")
        elif m.group("ord"):
            found.add(_ORDINAL[m.group("ord").lower()])
        else:
            found.add(f"Q{m.group('h')}")
    for m in _FISCAL_YEAR.finditer(text):
        y = m.group("y") or m.group("qy")
        found.add(f"FY{'20' + y if len(y) == 2 else y}")
    return frozenset(found)


def period_conflict(a: frozenset[str], b: frozenset[str]) -> bool:
    """Quarters and fiscal years are compared separately: "Q3" vs "Q3 FY2026" is fine."""
    for prefix in ("Q", "FY"):
        pa = {p for p in a if p.startswith(prefix)}
        pb = {p for p in b if p.startswith(prefix)}
        if pa and pb and not pa & pb:
            return True
    return False


# ------------------------------------------------------------------ direction

_UP_WORDS = (
    r"rise|rises|rising|rose|jump|jumps|jumped|jumping|soar|soars|soared|soaring|surge|surges|"
    r"surged|surging|climb|climbs|climbed|climbing|gain|gains|gained|rally|rallies|rallied|"
    r"spike|spikes|spiked|rebound|rebounds|rebounded|higher|up"
)
_DOWN_WORDS = (
    r"fall|falls|falling|fell|drop|drops|dropped|dropping|sink|sinks|sank|sinking|slide|slides|"
    r"slid|sliding|tumble|tumbles|tumbled|plunge|plunges|plunged|plunging|slump|slumps|slumped|"
    r"slip|slips|slipped|dip|dips|dipped|decline|declines|declined|lower|down|sell-off|selloff"
)
_STOCK = r"\b(?:stock|stocks|shares|share price)\b"
_UP = re.compile(rf"{_STOCK}[^.;:]{{0,25}}?\b(?:{_UP_WORDS})\b", re.IGNORECASE)
_DOWN = re.compile(rf"{_STOCK}[^.;:]{{0,25}}?\b(?:{_DOWN_WORDS})\b", re.IGNORECASE)


def direction(text: str) -> Direction | None:
    """Price-move direction, only for price-move style text (stock/shares + a move word)."""
    up = _UP.search(text)
    down = _DOWN.search(text)
    if up and down:
        return Direction.UP if up.end() <= down.end() else Direction.DOWN
    if up:
        return Direction.UP
    if down:
        return Direction.DOWN
    return None


# ------------------------------------------------------------------ counterparty

_DEAL_LEAD = re.compile(
    r"\b(?:acquire|acquires|acquiring|acquisition of|buy|buys|buying|purchase|purchases|"
    r"merge with|merger with|takeover of|bid for|stake in|invest(?:s|ing)?(?: \S+){0,3} in|"
    r"deal with|partners? with|partnership with|agreement with|"
    r"(?:acquired|bought|taken over) by)\s+",
    re.IGNORECASE,
)
_CAP_TOKEN = re.compile(r"(?=[\w&.'-]*[A-Z])[\w&.'-]+")
_SKIP: Final[frozenset[str]] = frozenset(
    {"a", "an", "the", "its", "his", "her", "their", "stake", "rival", "startup", "maker"}
)


def counterparty(text: str, own: Iterable[str] = ()) -> str | None:
    """For a watched company use only the other party of a resolved deal.
    Unscoped text features retain the original lexical object hint.
    """
    names = tuple(own)
    if names:
        party = deal(text, names)[1]
        return party.name.split()[0] if party else None
    for m in _DEAL_LEAD.finditer(text):
        for raw in text[m.end() :].split()[:4]:
            word = raw.strip(',.;:!?"()[]')
            if not word or word.lower() in _SKIP or word.startswith("$") or word[0].isdigit():
                continue
            if _CAP_TOKEN.fullmatch(word):
                return word.lower().removesuffix("'s")
            break
    return None


# ------------------------------------------------------------------ executive roles

_ROLES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = tuple(
    (name, re.compile(rx, re.IGNORECASE))
    for name, rx in (
        ("ceo", r"\bceo\b|\bchief executive\b"),
        ("cfo", r"\bcfo\b|\bchief financial\b|\bfinance chief\b"),
        ("coo", r"\bcoo\b|\bchief operating\b"),
        ("cto", r"\bcto\b|\bchief technology\b"),
        ("chair", r"\bchair(?:man|woman|person)?\b"),
        ("president", r"\bpresident\b"),
        ("counsel", r"\bgeneral counsel\b|\bchief legal\b"),
    )
)
EXEC_TYPES: Final[frozenset[EventType]] = frozenset(
    {EventType.EXEC_EXIT, EventType.EXEC_CHANGE_PLANNED}
)


def exec_roles(text: str) -> frozenset[str]:
    """Executive roles named in ``text`` ("ceo", "cfo", ...) [review #17]."""
    return frozenset(name for name, rx in _ROLES if rx.search(text))


# ------------------------------------------------------------------ guidance direction

_GUIDE_OBJ = (
    r"(?:its\s+|the\s+)?(?:full[- ]year\s+|annual\s+|quarterly\s+|fiscal(?:\s+\d{4})?\s+|"
    r"\d{4}\s+|(?:first|second|third|fourth)[- ]quarter\s+|q[1-4]\s+|revenue\s+|sales\s+|"
    r"profit\s+|earnings\s+)*(?:guidance|outlook|forecasts?)"
)
_GUIDE_UP = re.compile(
    rf"\b(?:raises?|raised|boosts?|boosted|hikes?|hiked|lifts?|lifted|ups|upgrades?)\s+{_GUIDE_OBJ}",
    re.IGNORECASE,
)
_GUIDE_DOWN = re.compile(
    rf"\b(?:cuts?|lowers?|lowered|slashes|slashed|trims?|trimmed|withdraws?|withdrew|pulls?|"
    rf"pulled|suspends?|suspended|reduces?|reduced)\s+{_GUIDE_OBJ}|\bprofit warning\b",
    re.IGNORECASE,
)
_GUIDE_FLAT = re.compile(
    rf"\b(?:reaffirms?|reaffirmed|maintains?|maintained|reiterates?|reiterated|keeps?|kept)\s+"
    rf"{_GUIDE_OBJ}|\b(?:guidance|outlook|forecast) unchanged\b",
    re.IGNORECASE,
)


def guidance_direction(text: str) -> str | None:
    """ "up" (raises guidance), "down" (cuts), "flat" (reaffirms), else None [review #17]."""
    for name, rx in (("up", _GUIDE_UP), ("down", _GUIDE_DOWN), ("flat", _GUIDE_FLAT)):
        if rx.search(text):
            return name
    return None


# ------------------------------------------------------------------ features and conflicts

_ROUNDUP_TEXT = re.compile(
    r"stocks? to watch|magnificent (?:seven|7)|\bmag 7\b|market wrap|biggest (?:stock )?movers|"
    r"stocks? making the biggest moves|top (?:stock )?movers|premarket movers|midday movers|"
    r"after[- ]hours movers|stock market today",
    re.IGNORECASE,
)


def is_roundup(article: Article) -> bool:
    """Roundup flag from the poller, >= 3 tickers, or a roundup phrase [O-23]."""
    return (
        ROUNDUP_FLAG in article.flags
        or len(article.tickers) >= ROUNDUP_MIN_TICKERS
        or bool(_ROUNDUP_TEXT.search(article.title))
    )


@dataclass(frozen=True, slots=True)
class Features:
    """What the guards compare, extracted once per article."""

    event_type: EventType | None
    periods: frozenset[str]
    money: tuple[float, ...]
    direction: Direction | None
    counterparty: Party | None
    roundup: bool = False
    roles: frozenset[str] = frozenset()
    guidance: str | None = None
    money_metrics: tuple[str, ...] = ()  # parallel to ``money``: "eps", "revenue" or ""

    @classmethod
    def of_text(
        cls, text: str, event_type: EventType | None = None, *, roundup: bool = False
    ) -> Features:
        money = parse_money_metrics(text)
        other = counterparty(text)
        return cls(
            event_type=event_type,
            periods=fiscal_periods(text),
            money=tuple(v for v, _ in money),
            money_metrics=tuple(k for _, k in money),
            direction=direction(text),
            counterparty=Party(other) if other else None,
            roundup=roundup,
            roles=exec_roles(text),
            guidance=guidance_direction(text),
        )

    @classmethod
    def of_article(cls, a: Article) -> Features:
        """Guards read the display title (original casing, for counterparties)."""
        return cls.of_text(a.title, a.event_type, roundup=is_roundup(a))


def money_evidence(a: Features, b: Features, tol: float) -> bool | None:
    """Matching, conflicting, or no comparable money evidence. Earnings
    amounts require the same explicit metric in both directions [O-64(d)].
    """
    earnings = EventType.EARNINGS in (a.event_type, b.event_type)
    return _compare_money(
        a.money, b.money, tol, a.money_metrics, b.money_metrics, earnings=earnings
    )


def type_conflict(a: EventType | None, b: EventType | None) -> bool:
    if a is None or b is None or a in GENERIC_TYPES or b in GENERIC_TYPES:
        return False
    return a is not b


def hard_conflict(
    a: Features | Article, b: Features | Article, money_tol: float = DEFAULT_MONEY_TOLERANCE
) -> str | None:
    """The first guard that blocks merging ``a`` with ``b``, or None."""
    fa = a if isinstance(a, Features) else Features.of_article(a)
    fb = b if isinstance(b, Features) else Features.of_article(b)
    if fa.roundup or fb.roundup:
        return "roundup"
    if type_conflict(fa.event_type, fb.event_type):
        return "type"
    if period_conflict(fa.periods, fb.periods):
        return "period"
    if money_evidence(fa, fb, money_tol) is False:
        return "money"
    if fa.direction and fb.direction and fa.direction is not fb.direction:
        return "direction"
    if fa.guidance and fb.guidance and fa.guidance != fb.guidance:
        return "direction"
    if (
        fa.roles
        and fb.roles
        and not fa.roles & fb.roles
        and (fa.event_type in EXEC_TYPES or fb.event_type in EXEC_TYPES)
    ):
        return "role"
    if fa.counterparty and fb.counterparty and not fa.counterparty.matches(fb.counterparty):
        return "counterparty"
    return None
