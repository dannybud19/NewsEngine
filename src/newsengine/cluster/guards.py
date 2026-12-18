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
# a comma ends the clause too: in "EPS of $0.81, revenue tops forecasts" the $0.81 is EPS
_CLAUSE_END = re.compile(r"[;|,]")
_METRIC_BEFORE: Final[int] = 40  # characters searched before the amount
_METRIC_AFTER: Final[int] = 20  # and after it ("$0.81 a share")
_DIRECT_SUFFIX = re.compile(
    r"\s*(?:(?:in|of)\s+)?(?:(?:adjusted|diluted|basic|non-gaap|gaap|net|total)\s+)*",
    re.IGNORECASE,
)


def _metric(text: str, start: int, end: int, previous_end: int) -> str:
    """Use the nearest introductory metric or a direct suffix such as "$1 a share".
    An incidental phrase like "on sales growth" does not label the preceding number.
    """
    before = _CLAUSE_END.split(text[max(previous_end, start - _METRIC_BEFORE) : start])[-1]
    after = _CLAUSE_END.split(text[end : end + _METRIC_AFTER])[0]
    best, best_gap = "", _METRIC_BEFORE + _METRIC_AFTER
    for name, pattern in _METRICS:
        for m in pattern.finditer(before):
            if len(before) - m.end() < best_gap:
                best, best_gap = name, len(before) - m.end()
    # In "EPS rose to $0.81 Net Sales Rose ...", the second metric starts a new
    # clause. Prefer the introductory metric unless a conjunction separates it.
    if best and not re.search(
        r"\b(?:and|but|while|with|on|as)\b", before[len(before) - best_gap :], re.I
    ):
        return best
    for name, pattern in _METRICS:
        nxt = pattern.search(after)
        if (
            nxt is not None
            and _DIRECT_SUFFIX.fullmatch(after[: nxt.start()])
            and nxt.start() < best_gap
        ):
            best, best_gap = name, nxt.start()
    return best


def parse_money_metrics(text: str) -> list[tuple[float, str]]:
    """Dollar amounts in ``text`` with what each measures ("eps", "revenue" or "")."""
    out: list[tuple[float, str]] = []
    previous_end = 0
    for m in _MONEY.finditer(text):
        value = float(m.group("num").replace(",", ""))
        unit = (m.group("unit") or "").lower()
        metric = _metric(text, m.start(), m.end(), previous_end)
        if out and text[previous_end : m.start()].strip().lower() in {"to", "-", "vs", "vs."}:
            # A comparison shares one metric, whether it precedes or follows the range.
            first_value, first_metric = out[-1]
            if not first_metric:
                out[-1] = first_value, metric
            metric = metric or first_metric
        out.append((round(value * _UNITS.get(unit, 1.0), 2), metric))
        previous_end = m.end()
    return out


def parse_money(text: str) -> list[float]:
    """Dollar amounts in ``text`` as floats: "$490M" == "$490 million" == "$0.49 billion"."""
    return [value for value, _ in parse_money_metrics(text)]


def _comparable(x: str, y: str) -> bool:
    """An EPS figure and a revenue figure never contradict each other; an unlabelled amount
    is compared with everything, as before."""
    return not x or not y or x == y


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
    xs, ys = list(a), list(b)
    ma = list(metrics_a) if len(metrics_a) == len(xs) else [""] * len(xs)
    mb = list(metrics_b) if len(metrics_b) == len(ys) else [""] * len(ys)
    pairs = [
        (x, y)
        for x, kx in zip(xs, ma, strict=True)
        for y, ky in zip(ys, mb, strict=True)
        if _comparable(kx, ky)
    ]
    if not pairs:
        return False
    return not any(money_match(x, y, tol) for x, y in pairs)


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


_LEAD_TAGS: Final[frozenset[str]] = frozenset(
    {"exclusive", "update", "breaking", "corrected", "report", "sources", "wrapup", "alert"}
)
_PARTY_CONNECTOR = re.compile(
    r"in|for|to|from|as|at|on|after|before|by|amid|with|and|or|of|over|under|"
    r"following|through|during|near|without|while|despite|into|outside|ahead|about"
)
_PARTY_PREDICATE = re.compile(
    r"says|agrees|agreed|set|plans|seeks|is|will|was|has|had|could|may|would|might|"
    r"expected|reportedly|likely|said|being|now|ready|poised|acquired|bought|gets|eyes|weighs",
    re.IGNORECASE,
)
_DEAL_TERMS = re.compile(
    r"(?:for|in|at|with|under)\s+"
    r"(?:(?:a|an|the|about|roughly|nearly|up to|over|around|more than|less than|"
    r"approximately|undisclosed|unspecified|estimated|reported|mix of|combination of|"
    r"all[- ](?:cash|stock)|cash[- ]and[- ]stock)\s+)*"
    r"(?:(?:us|ca|au)?[$£€¥]?\s*\d|(?:usd|eur|gbp|jpy|cad|aud)\s*\d|"
    r"(?:cash|stock|shares|fee|sum|amount|terms|price|deal|bid|transaction|"
    r"agreement|offer|valuation|talks)\b)",
    re.IGNORECASE,
)


def _cap_key(raw: str) -> str | None:
    """Lower-case key of one capitalised word ("Peloton's," -> "peloton"), else None."""
    word = raw.strip(',.;:!?"()[]')
    if not word or not _CAP_TOKEN.fullmatch(word):
        return None
    return re.sub(r"'s$", "", word.lower()) or None


def _via_is_name(name: list[str]) -> bool:
    """Distinguish Via (Transportation) from a phrase such as Via Outside Financing."""
    length = 2 if len(name) > 1 and _cap_key(name[1]) == "transportation" else 1
    tail = name[length:]
    if not tail or name[length - 1].endswith((",", ":", ";", ".")):
        return True
    # A preposition alone is ambiguous ("in house funding", "as yet
    # undisclosed financing"). Require a price or a deal phrase.
    if _DEAL_TERMS.match(" ".join(tail)):
        return True
    # A passive subject ends immediately before "acquired by" or "bought by".
    return tail[-1].lower() in {"be", "is", "was", "being", "been"} and (
        tail[0].lower() == "to" or _PARTY_PREDICATE.fullmatch(tail[0]) is not None
    )


def _party_name(words: list[str], index: int, key: str) -> str | None:
    """In 'TikTok rival Triller', the first name describes the target.
    An unnamed rival provides no positive evidence of a match.
    """
    if index + 1 < len(words) and words[index + 1].lower() in {"rival", "competitor", "challenger"}:
        name = words[index + 2 :]
        target = _cap_key(name[0]) if name else None
        if target is None or target in _SKIP or _PARTY_PREDICATE.fullmatch(target):
            return None
        # Recognise company names that also start with a preposition.
        if target == "about" and len(name) > 1 and _cap_key(name[1]) == "you":
            return target
        if _PARTY_CONNECTOR.fullmatch(target) or (target == "via" and not _via_is_name(name)):
            return None
        return target
    return key


def _subject(text: str, own: frozenset[str]) -> str | None:
    """The first company-like word of ``text`` that is not one of ``own``: the subject of a
    passive deal headline ("Activision agrees to be acquired by ..." -> "activision")."""
    words = text.split()
    for i, raw in enumerate(words):
        if raw.endswith(":"):
            continue  # "EXCLUSIVE:"
        key = _cap_key(re.sub(r"^\d+-", "", raw))  # "UPDATE 2-Activision"
        if key is None or key in _SKIP or key in _LEAD_TAGS or key in own:
            continue
        return _party_name(words, i, key)
    return None


def counterparty(text: str, own: Iterable[str] = ()) -> str | None:
    """The other company in a deal headline ("to buy Peloton" -> "peloton"), from the original
    casing: the first capitalised word after a deal verb. None when there is none.

    ``own`` names the watched company (ticker, company name, aliases). When the word after
    the deal verb is the watched company itself (passive voice: "Activision agrees to be
    acquired by Microsoft", read for MSFT), the counterparty is the headline's subject
    instead, so the active and the passive headline of one deal name the same counterparty
    [O-64(c)]."""
    mine = frozenset(w for name in own for w in name.lower().split())
    for m in _DEAL_LEAD.finditer(text):
        rest = text[m.end() :]
        words = rest.split()
        for i, raw in enumerate(words[:4]):
            word = raw.strip(',.;:!?"()[]')
            if not word or word.lower() in _SKIP:
                continue
            if word.startswith("$") or word[0].isdigit():
                continue
            key = _cap_key(word)
            if key is None:
                break
            if mine:  # resolve the target only for a ticker-specific deal
                key = _party_name(words, i, key)
            if key in mine:
                return _subject(text[: m.start()], mine)
            return key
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
    money_metrics: tuple[str, ...] = ()  # parallel to ``money``: "eps", "revenue" or ""

    @classmethod
    def of_text(
        cls, text: str, event_type: EventType | None = None, *, roundup: bool = False
    ) -> Features:
        money = parse_money_metrics(text)
        return cls(
            event_type=event_type,
            periods=fiscal_periods(text),
            money=tuple(v for v, _ in money),
            money_metrics=tuple(k for _, k in money),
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
    if money_conflict(
        fa.money, fb.money, money_tol, metrics_a=fa.money_metrics, metrics_b=fb.money_metrics
    ):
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
