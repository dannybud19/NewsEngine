"""news.relevance (BUILD_PLAN P4) [O-23, O-32]."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from newsengine.config import DEFAULT_TICKERS
from newsengine.models import NewsItem
from newsengine.news.relevance import RelevanceGate
from newsengine.taxonomy import SourceKind

T = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


@pytest.fixture
def gate() -> RelevanceGate:
    return RelevanceGate(DEFAULT_TICKERS)


def item(headline: str, tickers: tuple[str, ...] = (), **kw: object) -> NewsItem:
    return NewsItem(
        provider=str(kw.pop("provider", "finnhub_news")),
        url=str(kw.pop("url", "https://example.com/a")),
        headline=headline,
        published_at=T,
        first_seen_at=T,
        tickers=tickers,
        **kw,  # type: ignore[arg-type]
    )


def test_alphabet_headline_matches_googl(gate: RelevanceGate) -> None:
    it = item("Alphabet shares fall after antitrust ruling", ("GOOGL",))
    assert gate.score(it)["GOOGL"] >= 60
    assert gate.primary_tickers(it) == ["GOOGL"]
    # a GOOG-tagged item matches GOOGL (one alias map, O-32)
    goog = item("Alphabet shares fall after antitrust ruling", ("GOOG",))
    assert gate.watched_tags(goog) == {"GOOGL"}
    assert gate.score(goog)["GOOGL"] >= 60
    # Google and YouTube are aliases too
    assert gate.score(item("Google unveils Gemini 4", ("GOOG",)))["GOOGL"] == 90
    assert gate.score(item("YouTube to raise prices", ("GOOGL",)))["GOOGL"] == 90


def test_roundup_three_tickers(gate: RelevanceGate) -> None:
    it = item("Tech shares slide as bond yields climb", ("NVDA", "MSFT", "AAPL"))
    assert gate.is_roundup(it)
    scores = gate.score(it)
    assert set(scores) == {"NVDA", "MSFT", "AAPL"}
    assert all(s < 60 for s in scores.values())
    assert gate.primary_tickers(it) == []
    # roundup phrases count too, even with one tag
    assert gate.is_roundup(item("Stocks making the biggest moves midday: Nvidia", ("NVDA",)))
    assert gate.is_roundup(item("Magnificent Seven lose $500bn", ("NVDA",)))
    # three watched names in the headline, no tags
    assert gate.is_roundup(item("Nvidia, Apple and Amazon lead Nasdaq lower"))
    # a single-company story is not a roundup
    assert not gate.is_roundup(item("Nvidia beats estimates", ("NVDA",)))


def test_apple_fruit_not_relevant(gate: RelevanceGate) -> None:
    it = item("Apple harvest hits record in Washington state", provider="google_news")
    assert gate.score(it).get("AAPL", 0) < 60
    assert gate.primary_tickers(it) == []


def test_scores_by_rule(gate: RelevanceGate) -> None:
    assert gate.score(item("Nvidia beats estimates", ("NVDA",)))["NVDA"] == 90
    assert gate.score(item("Chip stocks rally", ("NVDA",)))["NVDA"] == 40
    assert gate.score(item("Chip stocks rally", snippet="Nvidia led the gains"))["NVDA"] == 15
    assert gate.score(item("$NVDA call volume jumps"))["NVDA"] == 50
    assert gate.score(item("Nvidia's CEO Jensen Huang speaks"))["NVDA"] == 50
    # word match only: "Applebee's" is not Apple
    assert "AAPL" not in gate.score(item("Applebee's expands menu"))
    # primary source with a matching CIK / own feed scores 100
    filing = item("NVIDIA CORP files 8-K (2.02)", ("NVDA",), source_kind=SourceKind.FILING)
    assert gate.score(filing) == {"NVDA": 100}
    assert not gate.is_roundup(filing)


def test_primary_tickers_order(gate: RelevanceGate) -> None:
    it = item("Microsoft and Nvidia expand AI deal", ("MSFT",))
    assert gate.primary_tickers(it) == ["MSFT"]  # 90; Nvidia only named, 50
    it2 = item("Microsoft and Nvidia expand AI deal", ("MSFT", "NVDA"))
    assert gate.primary_tickers(it2) == ["MSFT", "NVDA"]


def test_tag_plus_passing_mention_does_not_pass(gate: RelevanceGate) -> None:
    it = item("Fed holds rates; stocks rise", ("NVDA",), snippet="Nvidia and others gained.")
    assert gate.score(it)["NVDA"] < 60
    assert gate.primary_tickers(it) == []


def test_amazon_rainforest_not_relevant(gate: RelevanceGate) -> None:
    for tags in ((), ("AMZN",)):
        it = item("Amazon rainforest fires spread as drought deepens", tags)
        assert gate.score(it).get("AMZN", 0) < 60, tags
    river = item("Amazon river levels hit record low", ("AMZN",))
    assert gate.primary_tickers(river) == []
    # the company still matches, even next to a noun cue, when a market cue is there
    shares = item("Amazon shares rise after rainforest pledge", ("AMZN",))
    assert gate.score(shares)["AMZN"] == 90
    assert gate.score(item("Amazon to open new warehouses", ("AMZN",)))["AMZN"] == 90


def test_apple_fruit_false_positives(gate: RelevanceGate) -> None:
    for headline in ("Apple pie recipes for the holidays", "Apple growers face poor harvest"):
        tagged = item(headline, ("AAPL",))
        assert gate.score(tagged).get("AAPL", 0) < 60, headline
        assert gate.primary_tickers(tagged) == []
    # snippet context gives the noun away too
    juicy = item("Apple season arrives early", ("AAPL",), snippet="Orchards report record fruit.")
    assert gate.primary_tickers(juicy) == []
    # the company: a full-name or alias cue wins over the noun
    assert gate.score(item("Apple Inc. sponsors apple harvest festival", ("AAPL",)))["AAPL"] == 90
    assert gate.score(item("Apple unveils new iPhone", ("AAPL",)))["AAPL"] == 90


def test_roundup_never_returns_primary_tickers(gate: RelevanceGate) -> None:
    it = item("Nvidia, Apple and Amazon lead Nasdaq lower", ("NVDA",))
    assert gate.is_roundup(it)
    assert gate.primary_tickers(it) == []


def test_plural_products_count_but_plural_nouns_do_not(gate: RelevanceGate) -> None:
    assert gate.primary_tickers(item("Trump puts 25% tariff on iPhones", ("AAPL",))) == ["AAPL"]
    assert gate.primary_tickers(item("Prices of Apples rise after frost", ("AAPL",))) == []
