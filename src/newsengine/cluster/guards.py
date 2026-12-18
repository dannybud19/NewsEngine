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
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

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


def parse_money(text: str) -> list[float]:
    """Dollar amounts in ``text`` as floats: "$490M" == "$490 million" == "$0.49 billion"."""
    return [_amount(m) for m in _MONEY.finditer(text)]


def _amount(m: re.Match[str]) -> float:
    value = float(m.group("num").replace(",", ""))
    unit = (m.group("unit") or "").lower()
    return round(value * _UNITS.get(unit, 1.0), 2)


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
        result.append((_amount(match), labels.pop() if len(labels) == 1 else ""))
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


def money_conflict(
    a: Iterable[float], b: Iterable[float], tol: float = DEFAULT_MONEY_TOLERANCE
) -> bool:
    xs, ys = list(a), list(b)
    if not xs or not ys:
        return False
    return not any(money_match(x, y, tol) for x in xs for y in ys)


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


def counterparty(text: str) -> str | None:
    """The other company in a deal headline ("to buy Peloton" -> "peloton"), from the original
    casing: the first capitalised word after a deal verb. None when there is none."""
    for m in _DEAL_LEAD.finditer(text):
        rest = text[m.end() :]
        for raw in rest.split()[:4]:
            word = raw.strip(',.;:!?"()[]')
            if not word or word.lower() in _SKIP:
                continue
            if word.startswith("$") or word[0].isdigit():
                continue
            if _CAP_TOKEN.fullmatch(word):
                key = re.sub(r"'s$", "", word.lower())
                return key or None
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
    counterparty: str | None
    roundup: bool = False
    roles: frozenset[str] = frozenset()
    guidance: str | None = None
    metric: str = ""
    result_direction: str = ""
    issuer: str = ""

    @classmethod
    def of_text(
        cls, text: str, event_type: EventType | None = None, *, roundup: bool = False
    ) -> Features:
        figures = parse_money_metrics(text)
        metric, result_direction, issuer = (
            _reported_metric(text, figures[0][1]) if len(figures) == 1 else ("", "", "")
        )
        return cls(
            event_type=event_type,
            periods=fiscal_periods(text),
            money=tuple(value for value, _ in figures),
            metric=metric,
            result_direction=result_direction,
            issuer=issuer,
            direction=direction(text),
            counterparty=counterparty(text),
            roundup=roundup,
            roles=exec_roles(text),
            guidance=guidance_direction(text),
        )

    @classmethod
    def of_article(cls, a: Article) -> Features:
        """Guards read the display title (original casing, for counterparties)."""
        return cls.of_text(a.title, a.event_type, roundup=is_roundup(a))


def type_conflict(a: EventType | None, b: EventType | None) -> bool:
    if a is None or b is None or a in GENERIC_TYPES or b in GENERIC_TYPES:
        return False
    return a is not b


def hard_conflict(
    a: Features | Article,
    b: Features | Article,
    money_tol: float = DEFAULT_MONEY_TOLERANCE,
    *,
    cross_metric: bool = False,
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
    unlike_metrics = fa.event_type is fb.event_type is EventType.EARNINGS and {
        fa.metric,
        fb.metric,
    } == {"eps", "revenue"}
    allow_pair = cross_metric and unlike_metrics and fa.result_direction == fb.result_direction
    if not allow_pair and money_conflict(fa.money, fb.money, money_tol):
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
    if fa.counterparty and fb.counterparty and fa.counterparty != fb.counterparty:
        return "counterparty"
    return None
