"""Rule classifier (BUILD_PLAN P5) [D-07, O-23, O-27, O-34, research 03 s3.3]."""

from __future__ import annotations

import pytest

from newsengine.classify import Classification, classify, classify_text
from newsengine.config import DEFAULT_TICKERS
from newsengine.news.normalise import normalise_title
from newsengine.taxonomy import PRIMARY_CONFIDENCE, EventType, SourceKind
from newsengine.wording import eight_k_headline
from tests.unit.cluster.helpers import make_article

E = EventType


def _cls(headline: str, snippet: str | None = None) -> Classification:
    return classify(make_article(headline, snippet=snippet))


@pytest.mark.parametrize(
    ("headline", "expected"),
    [
        ("Nvidia CFO Colette Kress to resign", E.EXEC_EXIT),
        ("US bans Nvidia H20 exports to China", E.GOV_ACTION),
        ("Microsoft cuts full-year guidance", E.GUIDANCE),
        ("Apple Q1 results beat estimates", E.EARNINGS),
        ("Amazon to acquire iRobot for $1.7 billion", E.MA_ACQUIRER),
        ("Alphabet agrees to be acquired", E.TAKEOVER_TARGET),
        # the rest of research 04 section 11.2, so the merge tests rest on known types
        ("Satya Nadella stepping down as Microsoft chief executive", E.EXEC_EXIT),
        ("Nvidia forecasts fourth-quarter revenue above estimates", E.GUIDANCE),
        ("Beijing widens ban on Apple devices at state agencies", E.GOV_ACTION),
        ("Apple agrees to $490M settlement in investor suit", E.MAJOR_LEGAL),
        ("Microsoft hikes dividend 10%, boosts buyback to $60 billion", E.CAPITAL_ACTION),
        ("Amazon Web Services outage hits major websites", E.SECURITY_INCIDENT),
        ("Apple unveils new iPad Pro with M5 chip", E.PRODUCT),
        ("Microsoft names new chief operating officer", E.EXEC_CHANGE_PLANNED),
        ("Microsoft signs $10 billion Nvidia chip deal", E.BIG_DEAL),
        ("Morgan Stanley upgrades Apple to overweight", E.ANALYST),
        ("Shareholder files class action lawsuit against Amazon", E.LEGAL_MINOR),
        ("Nvidia director sells 50,000 shares", E.INSIDER),
        ("Microsoft to cut 2,000 jobs in gaming division", E.OTHER),
    ],
)
def test_core_types(headline: str, expected: EventType) -> None:
    assert _cls(headline).event_type is expected


@pytest.mark.parametrize(
    ("headline", "expected"),
    [
        ("Is NVDA a buy?", E.OPINION),
        ("Why Nvidia stock is down today", E.PRICE_EXPLAINER),
        ("Nvidia earnings preview: what to expect", E.OPINION),
        # a negative pattern wins over a positive one in the same headline
        ("3 reasons to buy Apple before it reports Q1 earnings", E.OPINION),
        ("Why Microsoft shares are falling after it cut guidance", E.PRICE_EXPLAINER),
        ("Investors who lost money on Amazon urged to contact law firm", E.OPINION),
        ("Nvidia shares rise ahead of quarterly earnings", E.OPINION),
    ],
)
def test_negative_patterns_first(headline: str, expected: EventType) -> None:
    assert _cls(headline).event_type is expected


def test_weak_price_explainer_only_without_another_type() -> None:
    assert _cls("Nvidia stock rises 3% in premarket trading").event_type is E.PRICE_EXPLAINER
    assert _cls("Nvidia shares fall as China export ban widens").event_type is E.GOV_ACTION


def test_hedge_lowers_confidence_and_sets_rumour() -> None:
    c = _cls("Amazon reportedly in talks to buy Peloton")
    assert c.event_type is E.MA_ACQUIRER
    assert c.confidence == pytest.approx(0.85 * 0.7)
    assert c.rumour is True
    plain = _cls("Amazon to buy Peloton")
    assert plain.confidence == pytest.approx(0.85)
    assert plain.rumour is False


def test_snippet_only_match_is_weaker() -> None:
    c = _cls("Nvidia: an update", snippet="The chipmaker said its CFO will resign next week.")
    assert c.event_type is E.EXEC_EXIT
    assert c.confidence == pytest.approx(0.6)


def test_two_types_keep_higher_severity_and_note_second() -> None:
    c = _cls("Apple to pay $490 million to settle shareholder lawsuit")
    assert c.event_type is E.MAJOR_LEGAL
    assert c.second_type is E.LEGAL_MINOR


def test_target_vs_acquirer_with_aliases() -> None:
    title, _ = normalise_title("Microsoft to acquire Nvidia in record deal")
    assert classify_text(title).event_type is E.MA_ACQUIRER
    as_target = classify_text(title, aliases=["Nvidia", "NVDA"])
    assert as_target.event_type is E.TAKEOVER_TARGET
    as_buyer = classify_text(title, aliases=["Microsoft", "MSFT"])
    assert as_buyer.event_type is E.MA_ACQUIRER


def test_planned_retirement_is_not_an_exit() -> None:
    assert _cls("Nvidia CFO to retire at the end of 2027").event_type is E.EXEC_CHANGE_PLANNED


def test_no_match_is_other_with_low_confidence() -> None:
    c = _cls("Amazon Prime Day sales hit record")
    assert c == Classification(E.OTHER, 0.5)


def test_primary_source_confidence() -> None:
    filing = make_article(
        "8-K: NVIDIA CORP (0001045810) Item 2.02",
        outlet="sec",
        source_kind=SourceKind.FILING,
        event_type=EventType.EARNINGS.value,
    )
    c = classify(filing)
    assert c.event_type is E.EARNINGS
    assert c.confidence == PRIMARY_CONFIDENCE == 0.95
    assert c.rumour is False
    # a company IR release gets primary confidence whatever its wording
    ir = make_article(
        "NVIDIA reportedly in talks to buy startup",
        outlet="nvidianews",
        source_kind=SourceKind.COMPANY,
    )
    c_ir = classify(ir)
    assert c_ir.confidence == 0.95 and c_ir.rumour is False
    # and so does an explicit primary flag
    forced = classify(make_article("Apple Q1 results beat estimates"), primary=True)
    assert forced.confidence == 0.95


def test_8k_item_refined_from_wording() -> None:
    departure = make_article(
        "8-K: Item 5.02 Chief Financial Officer to resign",
        outlet="sec",
        source_kind=SourceKind.FILING,
        event_type=EventType.EXEC_CHANGE_PLANNED.value,
    )
    assert classify(departure).event_type is E.EXEC_EXIT
    guidance = make_article(
        "8-K: Item 7.01 company raises full-year outlook",
        outlet="sec",
        source_kind=SourceKind.FILING,
        event_type=EventType.OTHER.value,
    )
    assert classify(guidance).event_type is E.GUIDANCE
    plain = make_article(
        "8-K: Item 5.02 appointment of director",
        outlet="sec",
        source_kind=SourceKind.FILING,
        event_type=EventType.EXEC_CHANGE_PLANNED.value,
    )
    assert classify(plain).event_type is E.EXEC_CHANGE_PLANNED


ALIASES = {
    "MSFT": ["MSFT", "Microsoft"],
    "NVDA": ["NVDA", "Nvidia"],
    "GOOGL": ["GOOGL", "Alphabet", "Google"],
}


@pytest.mark.parametrize(
    ("headline", "ticker", "expected"),
    [
        # review #17 item 1: the passive form is a target only for the company being bought
        ("Activision agrees to be acquired by Microsoft", "MSFT", E.MA_ACQUIRER),
        ("Nvidia agrees to be acquired by Microsoft", "NVDA", E.TAKEOVER_TARGET),
        ("Nvidia agrees to be acquired by Microsoft", "MSFT", E.MA_ACQUIRER),
        # item 2: one headline, a different type per ticker
        ("Microsoft to acquire Nvidia for $500 billion", "MSFT", E.MA_ACQUIRER),
        ("Microsoft to acquire Nvidia for $500 billion", "NVDA", E.TAKEOVER_TARGET),
        ("Broadcom makes takeover offer for Nvidia", "NVDA", E.TAKEOVER_TARGET),
        ("Broadcom bids for Nvidia in $500 billion offer", "NVDA", E.TAKEOVER_TARGET),
        ("Nvidia receives takeover bid from Broadcom", "NVDA", E.TAKEOVER_TARGET),
    ],
)
def test_deal_role_per_ticker(headline: str, ticker: str, expected: EventType) -> None:
    title, _ = normalise_title(headline)
    assert classify_text(title, aliases=ALIASES[ticker]).event_type is expected


@pytest.mark.parametrize(
    ("headline", "not_type"),
    [
        ("Apple bans employees from using ChatGPT", E.GOV_ACTION),
        ("Alphabet explores sale of Verily unit", E.TAKEOVER_TARGET),
        ("Nvidia CFO leaves guidance unchanged", E.EXEC_EXIT),
    ],
)
def test_review_false_positives(headline: str, not_type: EventType) -> None:
    assert _cls(headline).event_type is not not_type


def test_may_the_month_is_not_a_hedge() -> None:
    assert _cls("Nvidia to report Q1 earnings in May").rumour is False
    assert _cls("Nvidia Q1 results due May 28").rumour is False
    assert _cls("Nvidia may cut guidance").rumour is True


# ------------------------------------------------------------------ whose news [O-83, A3, A4]
WATCHED = {t.symbol: t for t in DEFAULT_TICKERS}


def _for(ticker: str, headline: str) -> Classification:
    t = WATCHED[ticker]
    return classify_text(
        normalise_title(headline)[0],
        aliases=[t.symbol, t.company, *t.aliases],
        executives=t.executives,
    )


@pytest.mark.parametrize(
    ("ticker", "headline"),
    [
        # products and units are not the company [council A4]
        ("GOOGL", "YouTube exits India"),
        ("MSFT", "Azure exits preview"),
        ("AMZN", "AWS leaves Lightsail behind"),
        ("AMZN", "Amazon cloud chief to step down"),
        # an executive goes somewhere, or says something
        ("NVDA", "Nvidia CEO Jensen Huang leaves Beijing after trade talks"),
        ("NVDA", "Nvidia CEO Huang departs for Taiwan"),
        ("MSFT", "Microsoft CEO Nadella says AI chief is leaving"),
        ("MSFT", "Amy Hood steps up cost cuts at Microsoft"),
        ("NVDA", "Huang returns as Nvidia CEO after stepping down in November"),
        ("NVDA", "Nvidia board reinstates Jensen Huang as CEO"),
        ("NVDA", "Kress steps down as interim CEO as Huang returns to Nvidia"),
        ("AAPL", "John Ternus takes over as Apple CEO"),
        ("AAPL", "Former Apple CEO John Sculley dies"),
        ("AAPL", "Apple retires the Lightning port"),
    ],
)
def test_not_an_executive_exit(ticker: str, headline: str) -> None:
    assert _for(ticker, headline).event_type is not E.EXEC_EXIT


@pytest.mark.parametrize(
    ("ticker", "headline"),
    [
        ("NVDA", "Jensen Huang resigns"),
        ("NVDA", "Nvidia\u2019s Huang quits"),
        ("MSFT", "Amy Hood to leave Microsoft"),
        ("AMZN", "Amazon chief executive to exit in January"),
        ("GOOGL", "Google boss steps down"),
        ("AAPL", "Apple board ousts Ternus"),
        ("AAPL", "Apple stunned by CEO departure"),
        # how the November 2026 news was worded
        ("NVDA", "NVIDIA Announces CEO Transition"),
        ("NVDA", "Nvidia names Kress interim CEO after Huang resignation"),
    ],
)
def test_executive_exits(ticker: str, headline: str) -> None:
    c = _for(ticker, headline)
    assert c.event_type is E.EXEC_EXIT and not c.doubts


@pytest.mark.parametrize(
    ("ticker", "headline", "expected"),
    [
        ("NVDA", "Microsoft to buy $10 billion of Nvidia chips", E.BIG_DEAL),
        ("AAPL", "Berkshire Hathaway buys Apple shares again", E.BIG_DEAL),
        ("GOOGL", "Perplexity offers to buy Google's Chrome for $34.5 billion", E.BIG_DEAL),
        ("GOOGL", "Microsoft bids for Google parent Alphabet", E.TAKEOVER_TARGET),
        ("AAPL", "Berkshire to take Apple private", E.TAKEOVER_TARGET),
        ("AMZN", "Amazon rejects takeover approach from Walmart", E.TAKEOVER_TARGET),
        ("NVDA", "HSBC upgrades Nvidia to buy", E.ANALYST),
        ("MSFT", "Microsoft pulls Outlook update after crashes", E.OTHER),
        # the first thing said is the news, the second its reason
        ("NVDA", "Nvidia cuts revenue forecast on China curbs", E.GUIDANCE),
        ("NVDA", "US bars Nvidia sales to China, forecast cut", E.GOV_ACTION),
    ],
)
def test_what_is_bought_and_what_is_cut(ticker: str, headline: str, expected: EventType) -> None:
    c = _for(ticker, headline)
    assert c.event_type is expected and not c.doubts


@pytest.mark.parametrize(
    ("ticker", "headline", "denial"),
    [
        ("AAPL", "Apple denies report that Ternus is leaving", True),
        ("AAPL", "Apple says Ternus is not stepping down", True),
        ("AAPL", "Apple dismisses rumours of a CEO exit", True),
        ("NVDA", "US denies Nvidia an export licence for China", False),  # a refusal
        ("AAPL", "Court denies Apple appeal", False),
        ("AMZN", "Amazon rejects takeover approach from Walmart", False),
    ],
)
def test_denials(ticker: str, headline: str, denial: bool) -> None:
    assert _for(ticker, headline).denial is denial


def test_threats_and_wishes_are_rumours() -> None:
    for h in (
        "Trump threatens to ban Nvidia chip sales to China",
        "Senators urge Trump to block Nvidia chip sales to China",
    ):
        c = _for("NVDA", h)
        assert c.event_type is E.GOV_ACTION and c.rumour


def test_a_directors_8k_is_not_an_exit() -> None:
    """The plain words for item 5.02 must not turn an appointment into a CEO exit."""
    filing = make_article(
        eight_k_headline("NVIDIA CORP", ["5.02", "9.01"]),
        outlet="sec",
        source_kind=SourceKind.FILING,
        event_type=EventType.EXEC_CHANGE_PLANNED.value,
    )
    assert classify(filing).event_type is E.EXEC_CHANGE_PLANNED
