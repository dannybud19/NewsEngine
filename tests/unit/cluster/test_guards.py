"""Hard merge guards (BUILD_PLAN P5) [O-17, research 04 s6]."""

from __future__ import annotations

import pytest

from newsengine.cluster.deals import company_ids, deal_numbers, deal_side
from newsengine.cluster.guards import (
    Features,
    counterparty,
    direction,
    fiscal_periods,
    guidance_direction,
    hard_conflict,
    is_roundup,
    money_conflict,
    parse_money,
    parse_money_metrics,
    period_conflict,
)
from newsengine.models import Direction
from newsengine.taxonomy import EventType
from tests.unit.cluster.helpers import make_article

E = EventType


def _f(text: str, et: EventType | None = None) -> Features:
    return Features.of_text(text, et)


# research 04 section 6 table rows: (a, type a, b, type b, guard)
CASES = [
    (
        "Nvidia beats estimates",
        E.EARNINGS,
        "Nvidia CFO resigns",
        E.EXEC_EXIT,
        "type",
    ),
    (
        "Alphabet Q3 earnings beat estimates",
        E.EARNINGS,
        "Alphabet Q2 earnings beat estimates",
        E.EARNINGS,
        "period",
    ),
    (
        "Microsoft to buy studio for $2 billion",
        E.OTHER,
        "Microsoft settles for $20 million",
        E.OTHER,
        "money",
    ),
    (
        "Nvidia stock rises 3% in premarket trading",
        E.PRICE_EXPLAINER,
        "Nvidia stock falls 3% in premarket trading",
        E.PRICE_EXPLAINER,
        "direction",
    ),
    (
        "Amazon in talks to buy Peloton",
        E.MA_ACQUIRER,
        "Amazon in talks to buy iRobot",
        E.MA_ACQUIRER,
        "counterparty",
    ),
]


@pytest.mark.parametrize(("a", "ta", "b", "tb", "guard"), CASES)
def test_each_guard_both_directions(
    a: str, ta: EventType, b: str, tb: EventType, guard: str
) -> None:
    assert hard_conflict(_f(a, ta), _f(b, tb)) == guard
    assert hard_conflict(_f(b, tb), _f(a, ta)) == guard
    # and the same pair with itself never conflicts
    assert hard_conflict(_f(a, ta), _f(a, ta)) is None


def test_money_parsing_equivalence() -> None:
    assert parse_money("$490M") == parse_money("$490 million") == parse_money("$0.49 billion")
    assert parse_money("$490M") == [490_000_000.0]
    assert parse_money("US$1,200 and $1.7bn") == [1200.0, 1_700_000_000.0]
    assert parse_money("no dollars here, 94%") == []
    assert not money_conflict([490e6], [500e6])  # within 5%
    assert money_conflict([490e6], [600e6])
    assert not money_conflict([], [1.0])


def test_percent_alone_never_conflicts() -> None:
    assert hard_conflict(_f("Nvidia up 3%"), _f("Nvidia up 4%")) is None
    assert hard_conflict(_f("Nvidia stock up 3%"), _f("Nvidia stock up 4% at the close")) is None


def test_fiscal_periods() -> None:
    assert fiscal_periods("NVIDIA Q3 earnings") == {"Q3"}
    assert fiscal_periods("fourth-quarter revenue") == {"Q4"}
    assert fiscal_periods("first quarter of fiscal 2026") == {"Q1", "FY2026"}
    assert fiscal_periods("FY26 outlook") == {"FY2026"}
    assert fiscal_periods("2Q profit") == {"Q2"}
    assert not period_conflict(frozenset({"Q3"}), frozenset({"Q3", "FY2026"}))
    assert period_conflict(frozenset({"Q1", "FY2026"}), frozenset({"Q1", "FY2027"}))
    assert not period_conflict(frozenset({"Q3"}), frozenset())


def test_direction_only_for_price_move_style() -> None:
    assert direction("Alphabet shares fall after DOJ ruling") is Direction.DOWN
    assert direction("Alphabet stock drops") is Direction.DOWN
    assert direction("Nvidia stock rises 3%") is Direction.UP
    assert direction("Nvidia beats as data center revenue jumps 94%") is None
    assert direction("Microsoft raises dividend") is None
    assert direction("Shares rise, then fall") is Direction.UP


def test_counterparty() -> None:
    assert counterparty("Amazon is in talks to buy Peloton, sources say") == "peloton"
    assert counterparty("Amazon to acquire iRobot for $1.7 billion") == "irobot"
    assert counterparty("Nvidia to invest $5 billion in Intel") == "intel"
    assert counterparty("Alphabet agrees to be acquired by Apple's rival") == "apple"
    assert counterparty("Microsoft to buy gaming studio for $2 billion") is None
    assert counterparty("Microsoft cuts guidance") is None


def test_literal_offer_expressions() -> None:
    assert deal_numbers(
        "Microsoft to buy Nvidia for $69 billion", "Closes in 2027."
    ) != deal_numbers(
        "Nvidia to be acquired by Microsoft", "The offer is $69   BILLION. Shares rose 5%."
    )
    assert deal_numbers("Expected to close by 2028", "Premium of 3.2 percent") == (
        "premium of 3.2 percent",
    )
    assert deal_numbers("Shares rose 5%", None) == deal_numbers("", "SHARES   ROSE 5%.")
    assert deal_numbers("Closes in 2027", "Closing in June 2028") == ()
    assert deal_numbers("Microsoft to buy Nvidia for $45", "The offer is $45.") is None
    assert deal_numbers("Microsoft to buy Nvidia", "$45 per share plus $45 per share") is None
    for amount in ("USD 45 billion", "$45 per share", "45 yen", "45 per preferred share"):
        assert deal_numbers(f"Microsoft to buy Nvidia for {amount}", None) == deal_numbers(
            "Nvidia to be acquired by Microsoft", f"The offer is {amount.upper()}."
        )
    for text in ("2027", "in 2027 dollars", "by 2027.50", "$2027", "3 countries", "5 shares"):
        assert deal_numbers(text, None)


def test_counterparty_seen_from_the_watched_company() -> None:
    names = company_ids({"MSFT": ["Microsoft", "Satya Nadella"], "ATVI": ["Activision"]})
    active = "Microsoft to acquire Activision for $69 billion"
    passive = "Activision agrees to be acquired by Microsoft"
    for title, voice in [(active, False), (passive, True)]:
        assert deal_side(title, "MSFT", E.MA_ACQUIRER, names) == ("ATVI", voice)
        assert deal_side(title, "ATVI", E.TAKEOVER_TARGET, names) == ("MSFT", voice)
    for partial in (
        "EXCLUSIVE: Activision to be bought by Microsoft, sources say",
        "UPDATE 2-Activision Blizzard to be taken over by Microsoft",
        "The deal with Microsoft is off",
        "Microsoft to acquire Nvidia, AMD chips for AI servers",
        "Microsoft to buy Nvidia, Intel chips for data centers",
    ):
        assert deal_side(partial, "MSFT", E.MA_ACQUIRER, names) is None
    assert counterparty(passive) == "microsoft"


def test_generic_types_never_type_conflict() -> None:
    assert hard_conflict(_f("a", E.OTHER), _f("b", E.EARNINGS)) is None
    assert hard_conflict(_f("a", E.OPINION), _f("b", E.EXEC_EXIT)) is None
    assert hard_conflict(_f("a", None), _f("b", E.EXEC_EXIT)) is None


def test_roundup_guard_and_detection() -> None:
    r = make_article("5 stocks to watch this week: Nvidia, Microsoft", ["MSFT", "NVDA"])
    single = make_article("Nvidia beats estimates")
    assert is_roundup(r)
    assert is_roundup(make_article("Nvidia, Apple and Amazon rally", ["AAPL", "AMZN", "NVDA"]))
    assert not is_roundup(single)
    assert hard_conflict(r, single) == "roundup"
    assert hard_conflict(single, r) == "roundup"


def test_role_guard_for_executive_news() -> None:
    ceo = _f("Apple CEO Tim Cook to step down", E.EXEC_EXIT)
    cfo = _f("Apple CFO Luca Maestri resigns", E.EXEC_EXIT)
    assert hard_conflict(ceo, cfo) == "role" and hard_conflict(cfo, ceo) == "role"
    same = _f("Tim Cook stepping down as Apple chief executive", E.EXEC_EXIT)
    assert hard_conflict(ceo, same) is None
    # roles only matter for executive news
    assert hard_conflict(_f("Apple CEO unveils iPhone", E.PRODUCT), _f("CFO talk", None)) is None


def test_guidance_direction_guard() -> None:
    assert guidance_direction("Microsoft raises full-year guidance") == "up"
    assert guidance_direction("Microsoft cuts its fiscal 2027 outlook") == "down"
    assert guidance_direction("Microsoft reaffirms guidance") == "flat"
    assert guidance_direction("Nvidia CFO leaves guidance unchanged") == "flat"
    assert guidance_direction("Nvidia forecasts revenue above estimates") is None
    raise_, cut = _f("raises guidance", E.GUIDANCE), _f("cuts guidance", E.GUIDANCE)
    assert hard_conflict(raise_, cut) == "direction" == hard_conflict(cut, raise_)


# ------------------------------------------------------------ O-64(d): EPS vs revenue
EPS = "Nvidia Q3 EPS $0.81 beats estimates"
REVENUE = "Nvidia Q3 revenue $35.1 billion tops estimates"


def test_money_metric_labels() -> None:
    assert parse_money_metrics(EPS) == [(0.81, "eps")]
    assert parse_money_metrics(REVENUE) == [(35.1e9, "revenue")]
    assert parse_money_metrics("Nvidia earns $0.81 a share on sales of $35.1B") == [
        (0.81, "eps"),
        (35.1e9, "revenue"),
    ]
    assert parse_money_metrics("Nvidia Q3 EPS $0.81, revenue $35.1 billion") == [
        (0.81, "eps"),
        (35.1e9, "revenue"),
    ]
    assert parse_money_metrics("Apple to pay $490 million to settle lawsuit") == [(490e6, "")]


def test_eps_and_revenue_figures_do_not_conflict() -> None:
    ft = Features.of_text
    assert (
        hard_conflict(
            ft(EPS, EventType.EARNINGS), ft(REVENUE, EventType.EARNINGS), cross_metric=True
        )
        is None
    )
    both = "Nvidia earns $0.81 a share on sales of $35.1B"
    assert hard_conflict(ft(both), ft(EPS)) is None
    assert hard_conflict(ft(both), ft(REVENUE)) is None


def test_same_metric_and_unlabelled_amounts_still_conflict() -> None:
    ft = Features.of_text
    assert hard_conflict(ft(EPS), ft("Nvidia Q3 EPS $0.62 misses estimates")) == "money"
    assert hard_conflict(ft(REVENUE), ft("Nvidia Q3 revenue $30.0 billion")) == "money"
    # an unlabelled amount is still compared with everything
    assert hard_conflict(ft(REVENUE), ft("Nvidia to pay $490 million fine")) == "money"
    # a matching revenue pair does not hide nothing: eps differs but revenue agrees -> merge
    assert hard_conflict(ft("EPS $0.81, revenue $35.1B"), ft("EPS $0.80; revenue $35.1B")) is None
    assert money_conflict([490e6], [600e6])


def test_metric_label_stops_at_a_comma() -> None:
    """Review round 1, finding 6: the nearest metric word must be in the same clause."""
    assert parse_money_metrics("Nvidia beats, EPS of $0.81, revenue tops forecasts") == [
        (0.81, "eps")
    ]
    assert parse_money_metrics("Nvidia posts $0.81 EPS, $35.1 billion revenue") == [
        (0.81, "eps"),
        (35.1e9, "revenue"),
    ]
    assert parse_money_metrics("Revenue tops forecasts, Nvidia to pay $0.01 dividend") == [
        (0.01, "")
    ]
    ft = Features.of_text
    a = ft("Nvidia Q3 earnings beat estimates, EPS of $0.81, revenue tops forecasts")
    revenue = "Nvidia Q3 earnings beat estimates, revenue $35.1 billion"
    assert hard_conflict(a, ft(revenue)) == "money"
    assert (
        hard_conflict(
            ft(
                "Nvidia Q3 earnings beat estimates, EPS of $0.81, revenue tops forecasts",
                E.EARNINGS,
            ),
            ft(revenue, E.EARNINGS),
            cross_metric=True,
        )
        is None
    )
    b = ft("Nvidia Q3 earnings beat estimates, EPS of $0.62, revenue tops forecasts")
    assert hard_conflict(a, b) == "money"
    assert hard_conflict(ft(REVENUE), ft("Nvidia Q3 revenue $30.0 billion")) == "money"
