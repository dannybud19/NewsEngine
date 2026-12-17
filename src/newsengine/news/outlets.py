"""The one outlet counter (ARCH 9.3) [O-23, O-34, O-38, research 03 s4, research 04 s8].

- ``outlet_key(item)``: the original publisher of one provider item. Precedence: the
  provider's publisher label (when it names a known outlet), then the RSS ``<source url>`` /
  publisher homepage, then the registrable domain (eTLD+1, from a bundled public-suffix
  snapshot so it works offline) of the canonical URL, then an unknown label. Aliases map
  labels and domains to one id (``Reuters``, ``reuters.com`` -> ``reuters``). Aggregators
  (Yahoo, Finnhub, Google News, MSN) are never an outlet: ``None`` unless an original
  publisher can be found behind them.
- ``count_outlets(articles, story_first_seen)``: distinct original publishers. Syndicated
  copies count once for the original (``syndicated_of``, or a wire credit such as
  ``WASHINGTON (AP) --``). Primary sources (filings, company IR, PR wires) set
  ``has_primary_source`` and add no weight [O-23]. ``weighted`` sums tier weights of outlets
  first seen within the 30 min window; ``velocity = 1 - exp(-W / k)``.
- ``corroboration(count)``: CONFIRMED (a primary source, or 2+ tier-1 newsrooms),
  MULTI_SOURCE (2+ distinct outlets), else SINGLE_SOURCE, shown as "unconfirmed" [O-38].
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from newsengine.models import Article, Corroboration, NewsItem
from newsengine.news.normalise import url_host
from newsengine.taxonomy import (
    AGGREGATORS,
    OUTLET_ALIASES,
    PRIMARY_SOURCE_KINDS,
    TIER_WEIGHT,
    VELOCITY_WINDOW,
    SourceKind,
    SourceTier,
    tier_for_outlet,
)

DEFAULT_VELOCITY_K = 2.0
ROUNDUP_FLAG = "roundup"

# Bundled snapshot of the multi-label public suffixes we are likely to meet (a subset of the
# Public Suffix List, Dec 2026). Single-label TLDs (com, io, net ...) need no entry.
PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "me.uk",
        "ltd.uk",
        "plc.uk",
        "com.au",
        "net.au",
        "org.au",
        "co.nz",
        "co.jp",
        "ne.jp",
        "or.jp",
        "co.in",
        "com.cn",
        "com.hk",
        "com.sg",
        "com.tw",
        "co.kr",
        "com.br",
        "com.mx",
        "com.ar",
        "co.za",
        "com.tr",
        "co.id",
        "com.my",
        "com.ph",
        "co.il",
        "com.ua",
        "github.io",
        "blogspot.com",
        "substack.com",
        "medium.com",
    }
)


def registrable_domain(host: str) -> str:
    """eTLD+1 of ``host``: ``uk.finance.yahoo.com`` -> ``yahoo.com``, ``bbc.co.uk`` stays."""
    host = host.lower().strip(".")
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    if ".".join(labels[-2:]) in PUBLIC_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


# Labels seen in feeds that taxonomy's alias table does not spell out yet.
EXTRA_ALIASES: dict[str, str] = {
    "yahoo finance": "yahoo",
    "yahoo news": "yahoo",
    "yahoo finance video": "yahoo",
    "msn money": "msn",
    "ap news": "ap",
    "the associated press": "ap",
    "bloomberg.com": "bloomberg",
    "bloomberg news": "bloomberg",
    "reuters.com": "reuters",
    "cnbc.com": "cnbc",
    "the motley fool": "fool",
}


def _alias(text: str) -> str | None:
    key = text.strip().lower()
    return OUTLET_ALIASES.get(key) or EXTRA_ALIASES.get(key)


def _is_aggregator_id(outlet: str) -> bool:
    return tier_for_outlet(outlet) is SourceTier.AGGREGATOR


def domain_outlet(url: str) -> str | None:
    """Outlet id from a URL's domain; None when it is an aggregator host."""
    host = url_host(url)
    if not host:
        return None
    reg = registrable_domain(host)
    if host in AGGREGATORS or reg in AGGREGATORS:
        return None
    for candidate in (host, reg):
        alias = _alias(candidate)
        if alias is not None:
            return None if _is_aggregator_id(alias) else alias
    return reg


def _slug(label: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "", label.lower())


def outlet_key(item: NewsItem) -> str | None:
    """Original publisher of ``item`` as a canonical outlet id, or None (aggregator only)."""
    label = (item.outlet_label or "").strip()
    if label:
        alias = _alias(label)
        if alias is not None and not _is_aggregator_id(alias):
            return alias
    source_url = item.extra.get("source_url")
    if isinstance(source_url, str) and source_url.strip():
        # the publisher's own homepage is authoritative: an aggregator here means no outlet
        return domain_outlet(source_url)
    found = domain_outlet(item.url)
    if found is not None:
        return found
    if label and _alias(label) is None:
        slug = _slug(label)
        return slug or None
    return None


def outlet_id_for(item: NewsItem) -> str:
    """Outlet id to store on the article: the original publisher, else the aggregator it came
    through (so the article still has an id), else ``unknown``."""
    key = outlet_key(item)
    if key is not None:
        return key
    label = _alias(item.outlet_label or "")
    if label is not None:
        return label
    host = url_host(item.url)
    reg = registrable_domain(host) if host else ""
    return _alias(host) or _alias(reg) or reg or "unknown"


# ------------------------------------------------------------------ counting


def velocity(weighted: float, k: float = DEFAULT_VELOCITY_K) -> float:
    """``V = 1 - exp(-W / k)`` (research 03 s4.2)."""
    return 1.0 - math.exp(-weighted / k) if weighted > 0 else 0.0


@dataclass(frozen=True)
class OutletCount:
    weighted: float  # W within the window (frozen for scoring)
    velocity: float  # V from W
    tier1_in_window: int
    distinct_total: int  # distinct independent outlets, any time
    has_primary_source: bool
    outlets: frozenset[str]  # every distinct independent outlet
    tier1_total: int = 0


def is_primary(article: Article) -> bool:
    if article.source_kind in PRIMARY_SOURCE_KINDS:
        return True
    return tier_for_outlet(article.outlet_id) is SourceTier.PRIMARY


def _original_outlet(article: Article, by_id: dict[str, Article]) -> str:
    seen: set[str] = set()
    current = article
    while current.syndicated_of and current.syndicated_of not in seen:
        seen.add(current.syndicated_of)
        original = by_id.get(current.syndicated_of)
        if original is None:
            break
        current = original
    for flag in current.flags:
        if flag.startswith("credit:"):
            return flag.split(":", 1)[1]
    return current.outlet_id


def count_outlets(
    articles: Sequence[Article],
    story_first_seen: datetime,
    window: timedelta = VELOCITY_WINDOW,
    k: float = DEFAULT_VELOCITY_K,
) -> OutletCount:
    """The only outlet counter. Used by scoring (V) and clustering (story stats) [O-23].

    Times are ``seen_at`` (when our poller saw it), not the publisher's clock (research 03
    s4.2). Roundup articles never count as an outlet (ARCH 9.2).
    """
    by_id = {a.id: a for a in articles}
    first_seen: dict[str, datetime] = {}
    has_primary = False
    for a in sorted(articles, key=lambda x: (x.seen_at, x.id)):
        if ROUNDUP_FLAG in a.flags:
            continue
        if is_primary(a):
            has_primary = True
            continue
        if a.source_kind is SourceKind.AGGREGATOR:
            continue
        outlet = _original_outlet(a, by_id)
        tier = tier_for_outlet(outlet)
        if tier is SourceTier.AGGREGATOR:
            continue
        if tier is SourceTier.PRIMARY:
            has_primary = True
            continue
        first_seen.setdefault(outlet, a.seen_at)
    cutoff = story_first_seen + window
    in_window = [o for o, t in first_seen.items() if t <= cutoff]
    weighted = round(sum(TIER_WEIGHT[tier_for_outlet(o)] for o in in_window), 6)
    tier1 = [o for o in first_seen if tier_for_outlet(o) is SourceTier.MAJOR]
    return OutletCount(
        weighted=weighted,
        velocity=velocity(weighted, k),
        tier1_in_window=sum(1 for o in in_window if tier_for_outlet(o) is SourceTier.MAJOR),
        distinct_total=len(first_seen),
        has_primary_source=has_primary,
        outlets=frozenset(first_seen),
        tier1_total=len(tier1),
    )


def corroboration(count: OutletCount) -> Corroboration:
    """CONFIRMED: a primary source or 2+ tier-1 newsrooms; MULTI_SOURCE: 2+ distinct outlets;
    SINGLE_SOURCE otherwise (the composer labels it "unconfirmed") [O-38, P1-D]."""
    if count.has_primary_source or count.tier1_total >= 2:
        return Corroboration.CONFIRMED
    if count.distinct_total >= 2:
        return Corroboration.MULTI_SOURCE
    return Corroboration.SINGLE_SOURCE
