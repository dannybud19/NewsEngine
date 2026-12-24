"""The one definition of event types, source tiers and outlet weights [O-23].

The classifier, clusterer, scorer and summariser all import from here. Nothing else in the
code base may define event types or outlet weights (ARCH 4.4, principle P7).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import IntEnum, StrEnum
from types import MappingProxyType
from typing import Final


class EventType(StrEnum):
    """18 event types (O-13 said 16; the real count is 18, consultant objection 2)."""

    TAKEOVER_TARGET = "takeover_target"
    GOV_ACTION = "gov_action"
    GUIDANCE = "guidance"
    EXEC_EXIT = "exec_exit"
    EARNINGS = "earnings"
    MAJOR_LEGAL = "major_legal"
    MA_ACQUIRER = "ma_acquirer"
    SECURITY_INCIDENT = "security_incident"
    EXEC_CHANGE_PLANNED = "exec_change_planned"
    BIG_DEAL = "big_deal"
    CAPITAL_ACTION = "capital_action"
    ANALYST = "analyst"
    PRODUCT = "product"
    LEGAL_MINOR = "legal_minor"
    INSIDER = "insider"
    PRICE_EXPLAINER = "price_explainer"
    OPINION = "opinion"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class TypeSpec:
    """Static facts about one event type.

    severity:  S in the news score, 0 to 10 [O-13]
    critical:  may interrupt before the price moves when confirmed [O-14, O-33]
    singleton: at most one live story of this type per ticker (merge rule 3a) [O-17]
    generic:   no type-conflict merge guard (catch-all types)
    """

    severity: int
    critical: bool = False
    singleton: bool = False
    generic: bool = False


_E = EventType

SPEC: Final[MappingProxyType[EventType, TypeSpec]] = MappingProxyType(
    {
        _E.TAKEOVER_TARGET: TypeSpec(10, critical=True, singleton=True),
        _E.GOV_ACTION: TypeSpec(9, critical=True, singleton=True),
        _E.GUIDANCE: TypeSpec(9, critical=True, singleton=True),
        _E.EXEC_EXIT: TypeSpec(8, critical=True, singleton=True),
        _E.EARNINGS: TypeSpec(8, singleton=True),
        _E.MAJOR_LEGAL: TypeSpec(7),
        _E.MA_ACQUIRER: TypeSpec(6, singleton=True),  # merge also needs same counterparty
        _E.SECURITY_INCIDENT: TypeSpec(6),
        _E.EXEC_CHANGE_PLANNED: TypeSpec(5),
        _E.BIG_DEAL: TypeSpec(5),
        _E.CAPITAL_ACTION: TypeSpec(4, singleton=True),
        _E.ANALYST: TypeSpec(4),
        _E.PRODUCT: TypeSpec(3),
        _E.LEGAL_MINOR: TypeSpec(3),
        _E.INSIDER: TypeSpec(1),
        _E.PRICE_EXPLAINER: TypeSpec(0, generic=True),
        _E.OPINION: TypeSpec(0, generic=True),
        _E.OTHER: TypeSpec(2, generic=True),
    }
)

CRITICAL_TYPES: Final[frozenset[EventType]] = frozenset(t for t, s in SPEC.items() if s.critical)
SINGLETON_TYPES: Final[frozenset[EventType]] = frozenset(t for t, s in SPEC.items() if s.singleton)
GENERIC_TYPES: Final[frozenset[EventType]] = frozenset(t for t, s in SPEC.items() if s.generic)

# Research 04 lowercase names -> our enum (ARCH 4.4).
RESEARCH_NAME_MAP: Final[MappingProxyType[str, EventType]] = MappingProxyType(
    {
        "earnings": _E.EARNINGS,
        "guidance": _E.GUIDANCE,
        "ceo_exit": _E.EXEC_EXIT,
        "cfo_exit": _E.EXEC_EXIT,
        "acquisition_target": _E.TAKEOVER_TARGET,
        "acquirer_deal": _E.MA_ACQUIRER,
        "regulatory_ban": _E.GOV_ACTION,
        "dividend_change": _E.CAPITAL_ACTION,
        "buyback": _E.CAPITAL_ACTION,
        "stock_split": _E.CAPITAL_ACTION,
        "index_change": _E.OTHER,
    }
)

# SEC 8-K item codes -> default event type [O-34]. The rule classifier (P5) refines two of them
# from wording: 5.02 with departure wording -> EXEC_EXIT, 7.01 with guidance wording -> GUIDANCE.
EIGHT_K_ITEM_MAP: Final[MappingProxyType[str, EventType]] = MappingProxyType(
    {
        "1.01": _E.BIG_DEAL,
        "1.05": _E.SECURITY_INCIDENT,
        "2.01": _E.MA_ACQUIRER,
        "2.02": _E.EARNINGS,
        "5.02": _E.EXEC_CHANGE_PLANNED,
        "7.01": _E.OTHER,
        "8.01": _E.OTHER,
    }
)
EIGHT_K_DEFAULT: Final[EventType] = _E.OTHER
# The same codes in plain words, for the headline Danny reads. The classifier reads that
# headline too: 5.02 covers appointments and pay as well as exits, so its words must not say
# that anybody left, or every new director would become a critical CEO exit.
EIGHT_K_LABELS: Final[MappingProxyType[str, str]] = MappingProxyType(
    {
        "1.01": "major agreement entered",
        "1.02": "major agreement ended",
        "1.03": "bankruptcy or receivership",
        "1.04": "mine safety report",
        "1.05": "cybersecurity incident",
        "2.01": "purchase or disposal of assets completed",
        "2.02": "financial results",
        "2.03": "new debt or similar obligation",
        "2.04": "debt repayment brought forward",
        "2.05": "restructuring costs",
        "2.06": "asset write-down",
        "3.01": "stock exchange listing notice",
        "3.02": "new shares placed privately",
        "3.03": "change to shareholder rights",
        "4.01": "change of auditor",
        "4.02": "past financial statements no longer reliable",
        "5.01": "change of control of the company",
        "5.02": "change to directors, senior officers or their pay",
        "5.03": "change to bylaws or fiscal year",
        "5.04": "pause in trading under an employee plan",
        "5.05": "change to the code of ethics",
        "5.06": "change in shell company status",
        "5.07": "shareholder vote",
        "5.08": "shareholder nominations for the board",
        "7.01": "information for investors",
        "8.01": "other company news",
        "9.01": "financial statements and exhibits",
    }
)
FORM_TYPE_MAP: Final[MappingProxyType[str, EventType]] = MappingProxyType({"4": _E.INSIDER})


def event_type_for_8k_item(item: str) -> EventType:
    """Default event type for one 8-K item code such as ``"2.02"``."""
    return EIGHT_K_ITEM_MAP.get(item.strip(), EIGHT_K_DEFAULT)


# ------------------------------------------------------------------ sources and outlets


class SourceKind(StrEnum):
    """Where an article came from. filing/company/wire are primary sources (tier 0)."""

    NEWS = "news"
    FILING = "filing"
    COMPANY = "company"
    WIRE = "wire"
    AGGREGATOR = "aggregator"


PRIMARY_SOURCE_KINDS: Final[frozenset[SourceKind]] = frozenset(
    {SourceKind.FILING, SourceKind.COMPANY, SourceKind.WIRE}
)


class SourceTier(IntEnum):
    PRIMARY = 0
    MAJOR = 1
    FINANCIAL = 2
    OTHER = 3
    AGGREGATOR = 4


# Velocity weight per tier. Primary sources confirm the fact (confidence 0.95, has_primary_source)
# but add no outlet weight [O-23]. Aggregators are never an outlet unless they are the author.
TIER_WEIGHT: Final[MappingProxyType[SourceTier, float]] = MappingProxyType(
    {
        SourceTier.PRIMARY: 0.0,
        SourceTier.MAJOR: 1.0,
        SourceTier.FINANCIAL: 0.6,
        SourceTier.OTHER: 0.25,
        SourceTier.AGGREGATOR: 0.0,
    }
)
PRIMARY_CONFIDENCE: Final[float] = 0.95

# Hosts that republish other people's work. Never counted as an outlet unless original author.
AGGREGATORS: Final[frozenset[str]] = frozenset(
    {
        "yahoo.com",
        "finance.yahoo.com",
        "finnhub.io",
        "news.google.com",
        "msn.com",
    }
)

# Press-release wires: primary sources (they confirm), never independent coverage [O-23, O-34].
PRIMARY_WIRES: Final[frozenset[str]] = frozenset(
    {
        "prnewswire.com",
        "businesswire.com",
        "globenewswire.com",
        "accesswire.com",
    }
)

# Provider labels and domains -> canonical outlet id (research 02 section 6, research 04 section 8).
OUTLET_ALIASES: Final[MappingProxyType[str, str]] = MappingProxyType(
    {
        "reuters": "reuters",
        "reuters.com": "reuters",
        "bloomberg": "bloomberg",
        "bloomberg.com": "bloomberg",
        "wsj": "wsj",
        "wsj.com": "wsj",
        "wall street journal": "wsj",
        "the wall street journal": "wsj",
        "dow jones": "wsj",
        "dowjones.com": "wsj",
        "ap": "ap",
        "associated press": "ap",
        "apnews.com": "ap",
        "cnbc": "cnbc",
        "cnbc.com": "cnbc",
        "ft": "ft",
        "financial times": "ft",
        "ft.com": "ft",
        "marketwatch": "marketwatch",
        "marketwatch.com": "marketwatch",
        "barron's": "barrons",
        "barrons": "barrons",
        "barrons.com": "barrons",
        "investing.com": "investing",
        "fortune": "fortune",
        "fortune.com": "fortune",
        "business insider": "businessinsider",
        "businessinsider.com": "businessinsider",
        "techcrunch": "techcrunch",
        "techcrunch.com": "techcrunch",
        "the verge": "theverge",
        "theverge.com": "theverge",
        "motley fool": "fool",
        "fool.com": "fool",
        "zacks": "zacks",
        "zacks.com": "zacks",
        "seekingalpha": "seekingalpha",
        "seeking alpha": "seekingalpha",
        "seekingalpha.com": "seekingalpha",
        "investorplace": "investorplace",
        "investorplace.com": "investorplace",
        "benzinga": "benzinga",
        "benzinga.com": "benzinga",
        "pr newswire": "prnewswire",
        "prnewswire.com": "prnewswire",
        "business wire": "businesswire",
        "businesswire.com": "businesswire",
        "globenewswire": "globenewswire",
        "globenewswire.com": "globenewswire",
        "accesswire": "accesswire",
        "accesswire.com": "accesswire",
        "sec": "sec",
        "sec.gov": "sec",
        "yahoo": "yahoo",
        "yahoo.com": "yahoo",
        "finance.yahoo.com": "yahoo",
        "finnhub": "finnhub",
        "finnhub.io": "finnhub",
        "google news": "googlenews",
        "news.google.com": "googlenews",
        "msn": "msn",
        "msn.com": "msn",
    }
)

# Canonical outlet id -> tier. Unknown outlets default to SourceTier.OTHER.
OUTLET_TIERS: Final[MappingProxyType[str, SourceTier]] = MappingProxyType(
    {
        "sec": SourceTier.PRIMARY,
        "prnewswire": SourceTier.PRIMARY,
        "businesswire": SourceTier.PRIMARY,
        "globenewswire": SourceTier.PRIMARY,
        "accesswire": SourceTier.PRIMARY,
        "reuters": SourceTier.MAJOR,
        "bloomberg": SourceTier.MAJOR,
        "wsj": SourceTier.MAJOR,
        "ap": SourceTier.MAJOR,
        "cnbc": SourceTier.MAJOR,
        "ft": SourceTier.MAJOR,
        "marketwatch": SourceTier.FINANCIAL,
        "barrons": SourceTier.FINANCIAL,
        "investing": SourceTier.FINANCIAL,
        "fortune": SourceTier.FINANCIAL,
        "businessinsider": SourceTier.FINANCIAL,
        "techcrunch": SourceTier.FINANCIAL,
        "theverge": SourceTier.FINANCIAL,
        "fool": SourceTier.OTHER,
        "zacks": SourceTier.OTHER,
        "seekingalpha": SourceTier.OTHER,
        "investorplace": SourceTier.OTHER,
        "benzinga": SourceTier.OTHER,
        "yahoo": SourceTier.AGGREGATOR,
        "finnhub": SourceTier.AGGREGATOR,
        "googlenews": SourceTier.AGGREGATOR,
        "msn": SourceTier.AGGREGATOR,
    }
)


def tier_for_outlet(outlet_id: str) -> SourceTier:
    """Tier of a canonical outlet id; unknown outlets are tier 3 (OTHER)."""
    return OUTLET_TIERS.get(outlet_id, SourceTier.OTHER)


# One window for velocity scoring and clustering pickup [O-23].
VELOCITY_WINDOW: Final[timedelta] = timedelta(minutes=30)
# An article that mentions this many watched tickers or more is a roundup [O-23].
ROUNDUP_MIN_TICKERS: Final[int] = 3
