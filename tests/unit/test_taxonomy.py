from __future__ import annotations

from newsengine.taxonomy import (
    AGGREGATORS,
    CRITICAL_TYPES,
    EIGHT_K_ITEM_MAP,
    FORM_TYPE_MAP,
    OUTLET_ALIASES,
    OUTLET_TIERS,
    PRIMARY_WIRES,
    RESEARCH_NAME_MAP,
    ROUNDUP_MIN_TICKERS,
    SPEC,
    TIER_WEIGHT,
    VELOCITY_WINDOW,
    EventType,
    SourceTier,
    event_type_for_8k_item,
    tier_for_outlet,
)


def test_eighteen_types() -> None:
    assert len(EventType) == 18
    assert set(SPEC) == set(EventType)
    assert all(0 <= s.severity <= 10 for s in SPEC.values())


def test_critical_set() -> None:
    assert CRITICAL_TYPES == {
        EventType.TAKEOVER_TARGET,
        EventType.GOV_ACTION,
        EventType.GUIDANCE,
        EventType.EXEC_EXIT,
    }


def test_severity_table_spot_checks() -> None:
    assert SPEC[EventType.TAKEOVER_TARGET].severity == 10
    assert SPEC[EventType.EARNINGS].severity == 8
    assert SPEC[EventType.EARNINGS].singleton and not SPEC[EventType.EARNINGS].critical
    assert SPEC[EventType.OTHER].generic and SPEC[EventType.OTHER].severity == 2


def test_primary_wires_weight_zero() -> None:
    assert TIER_WEIGHT[SourceTier.PRIMARY] == 0
    assert TIER_WEIGHT[SourceTier.AGGREGATOR] == 0
    assert TIER_WEIGHT[SourceTier.MAJOR] == 1.0
    for wire in PRIMARY_WIRES:
        assert tier_for_outlet(OUTLET_ALIASES[wire]) is SourceTier.PRIMARY


def test_8k_map() -> None:
    assert EIGHT_K_ITEM_MAP["2.02"] is EventType.EARNINGS
    assert EIGHT_K_ITEM_MAP["1.05"] is EventType.SECURITY_INCIDENT
    assert EIGHT_K_ITEM_MAP["1.01"] is EventType.BIG_DEAL
    assert event_type_for_8k_item(" 2.01 ") is EventType.MA_ACQUIRER
    assert event_type_for_8k_item("9.99") is EventType.OTHER
    assert FORM_TYPE_MAP["4"] is EventType.INSIDER


def test_outlets_and_constants() -> None:
    assert "news.google.com" in AGGREGATORS
    assert all(v in OUTLET_TIERS for v in OUTLET_ALIASES.values())
    assert tier_for_outlet("some-blog") is SourceTier.OTHER
    assert VELOCITY_WINDOW.total_seconds() == 30 * 60
    assert ROUNDUP_MIN_TICKERS == 3
    assert RESEARCH_NAME_MAP["ceo_exit"] is EventType.EXEC_EXIT
