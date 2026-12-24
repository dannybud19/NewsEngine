"""Relevance gate with the per-ticker alias map (ARCH 9.2) [O-23, O-32, research 03 s3.2].

| Check                                                             | Score |
|-------------------------------------------------------------------|-------|
| primary source (EDGAR CIK match, own IR feed)                     | 100   |
| provider tags the ticker (GOOG counts for GOOGL)                  | +40   |
| headline names the ticker, company or an alias (word match)       | +50   |
| snippet only                                                      | +15   |
| roundup (>= 3 watched tickers, or a roundup phrase)               | -30   |

Keep at ``>= relevance_min`` (60). Two tightenings over ARCH 9.2 [review #15]:

- a snippet-only mention scores 15, not 20, so a provider tag plus a passing mention (55)
  does not pass: the item must name the company in the headline, or be a primary source;
- ambiguous names ("Apple", "Amazon") do not count when the text has a common-noun cue
  (pie, orchard, rainforest, river ...) and no company cue (ticker, full company name,
  another alias, or a market word such as shares, stock, earnings, CEO).

Roundups never return primary tickers. Roundups are routed to the per-day roundup bucket: they
never seed a story and never count as an outlet. Price triggers run on GOOGL only; news
matching uses the full alias list (GOOG, Alphabet, Google, YouTube) [O-32].
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from newsengine.config import TickerConfig
from newsengine.models import NewsItem
from newsengine.taxonomy import PRIMARY_SOURCE_KINDS, ROUNDUP_MIN_TICKERS, SourceKind

PRIMARY_SCORE = 100
TAG_SCORE = 40
HEADLINE_SCORE = 50
SNIPPET_SCORE = 15
ROUNDUP_PENALTY = 30
DEFAULT_RELEVANCE_MIN = 60

ROUNDUP_PATTERNS: tuple[str, ...] = (
    r"stocks? to watch",
    r"magnificent (?:seven|7)",
    r"\bmag 7\b",
    r"market wrap",
    r"biggest (?:stock )?movers",
    r"stocks? making the biggest moves",
    r"top (?:stock )?movers",
    r"stock market today",
    r"morning bid",
    r"week ahead",
    r"premarket movers",
    r"midday movers",
    r"after[- ]hours movers",
    r"\bwall street (?:closes|ends|opens)\b",
    r"\bdow,? s&p",
)
_ROUNDUP = re.compile("|".join(ROUNDUP_PATTERNS), re.IGNORECASE)

# Watched names that are also common nouns, with the words that give the noun away.
AMBIGUOUS_NAMES: dict[str, tuple[str, ...]] = {
    "apple": (
        "pie", "pies", "fruit", "fruits", "orchard", "orchards", "harvest", "cider",
        "recipe", "recipes", "juice", "growers", "farm", "farms", "tree", "trees", "crop",
        "crops", "apples", "caramel", "baking",
    ),
    "amazon": (
        "rainforest", "rainforests", "river", "basin", "jungle", "deforestation", "forest",
        "forests", "tribe", "tribes", "indigenous", "wildfire", "wildfires", "drought",
        "biodiversity", "species",
    ),
}  # fmt: skip
MARKET_CUES = re.compile(
    r"\b(?:shares?|stocks?|earnings|revenue|profit|ceo|investors?|nasdaq|analysts?|"
    r"market cap|valuation|quarter|guidance|antitrust|lawsuit|iphone|prime|aws)\b",
    re.IGNORECASE,
)
_TICKER_LIKE = re.compile(r"^[A-Z][A-Z.]{0,5}$")


def _word(term: str) -> re.Pattern[str]:
    # word match, case-insensitive; "$NVDA" and "Nvidia's" both match, and so does the plural
    # of a product ("tariff on iPhones"), but not "Apples" or "Amazons"
    plural = "" if _TICKER_LIKE.match(term) or term.lower() in AMBIGUOUS_NAMES else "s?"
    return re.compile(
        r"(?<![A-Za-z0-9])\$?" + re.escape(term) + plural + r"(?![A-Za-z0-9])", re.IGNORECASE
    )


@dataclass(frozen=True)
class _TickerRule:
    symbol: str
    tags: frozenset[str]  # provider tags that mean this ticker (symbol + ticker-like aliases)
    patterns: tuple[re.Pattern[str], ...]  # unambiguous names
    ambiguous: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = ()  # (name, noun cues)


class RelevanceGate:
    def __init__(
        self,
        tickers_cfg: Sequence[TickerConfig],
        *,
        relevance_min: float = DEFAULT_RELEVANCE_MIN,
        roundup_min_tickers: int = ROUNDUP_MIN_TICKERS,
    ) -> None:
        self.relevance_min = relevance_min
        self.roundup_min_tickers = roundup_min_tickers
        rules = []
        for t in tickers_cfg:
            tags = {t.symbol} | {a.upper() for a in t.aliases if _TICKER_LIKE.match(a)}
            company = re.sub(
                r",?\s+(Inc\.?|Corporation|Corp\.?|Co\.?|Ltd\.?|plc)$", "", t.company
            ).strip()
            terms = {t.symbol, t.company, company, *t.aliases}
            plain = [x for x in terms if x and x.lower() not in AMBIGUOUS_NAMES]
            patterns = tuple(_word(term) for term in sorted(plain, key=len, reverse=True))
            ambiguous = tuple(
                (
                    _word(x),
                    re.compile(r"\b(?:" + "|".join(AMBIGUOUS_NAMES[x.lower()]) + r")\b", re.I),
                )
                for x in sorted(terms - set(plain))
            )
            rules.append(_TickerRule(t.symbol, frozenset(tags), patterns, ambiguous))
        self._rules = tuple(rules)
        self._tag_map = {tag: r.symbol for r in self._rules for tag in r.tags}

    @property
    def symbols(self) -> list[str]:
        return [r.symbol for r in self._rules]

    def watched_tags(self, item: NewsItem) -> set[str]:
        """Watched symbols the provider tagged (aliases resolved: GOOG -> GOOGL)."""
        return {self._tag_map[t.upper()] for t in item.tickers if t.upper() in self._tag_map}

    def _mentions(self, text: str | None, context: str = "") -> set[str]:
        """Watched tickers named in ``text``; ``context`` (headline + snippet) decides
        whether an ambiguous name means the company or the noun."""
        if not text:
            return set()
        ctx = f"{text} {context}"
        out = set()
        for r in self._rules:
            if any(p.search(text) for p in r.patterns):
                out.add(r.symbol)
                continue
            for name, nouns in r.ambiguous:
                if not name.search(text):
                    continue
                company_cue = any(p.search(ctx) for p in r.patterns) or MARKET_CUES.search(ctx)
                if company_cue or not nouns.search(ctx):
                    out.add(r.symbol)
                    break
        return out

    def is_roundup(self, item: NewsItem) -> bool:
        """Tags or names >= 3 watched tickers, or matches a roundup phrase [O-23]."""
        if item.source_kind in PRIMARY_SOURCE_KINDS:
            return False
        if len(self.watched_tags(item)) >= self.roundup_min_tickers:
            return True
        if len(self._mentions(item.headline, item.snippet or "")) >= self.roundup_min_tickers:
            return True
        return bool(_ROUNDUP.search(item.headline))

    def score(self, item: NewsItem) -> dict[str, int]:
        """Relevance per watched ticker (only tickers with a non-zero signal are listed)."""
        tagged = self.watched_tags(item)
        context = f"{item.headline} {item.snippet or ''}"
        in_headline = self._mentions(item.headline, context)
        in_snippet = self._mentions(item.snippet, context)
        primary = item.source_kind in (SourceKind.FILING, SourceKind.COMPANY)
        roundup = self.is_roundup(item)
        out: dict[str, int] = {}
        for sym in self.symbols:
            if primary and sym in tagged:
                out[sym] = PRIMARY_SCORE
                continue
            s = 0
            if sym in tagged:
                s += TAG_SCORE
            if sym in in_headline:
                s += HEADLINE_SCORE
            elif sym in in_snippet:
                s += SNIPPET_SCORE
            if s == 0:
                continue
            if roundup:
                s -= ROUNDUP_PENALTY
            out[sym] = max(0, s)
        return out

    def primary_tickers(self, item: NewsItem) -> list[str]:
        """Tickers at or above ``relevance_min``, best first (ties by symbol); none for a
        roundup (it is routed to the roundup bucket instead)."""
        if self.is_roundup(item):
            return []
        scores = self.score(item)
        keep = [(s, sym) for sym, s in scores.items() if s >= self.relevance_min]
        return [sym for _, sym in sorted(keep, key=lambda x: (-x[0], x[1]))]
