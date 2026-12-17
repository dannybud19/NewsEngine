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
    assert gate.score(item("Chip stocks rally", snippet="Nvidia led the gains"))["NVDA"] == 20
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
