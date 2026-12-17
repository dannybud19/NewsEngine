"""Word shingles and Jaccard (BUILD_PLAN P5) [O-17, research 04 s4]."""

from __future__ import annotations

import pytest

from newsengine.cluster.shingles import copy_similarity, jaccard, shingles, tokens


def test_tokens_keep_numbers_and_percent() -> None:
    assert tokens("Nvidia revenue jumps 94% to $35.1B!") == [
        "nvidia",
        "revenue",
        "jumps",
        "94%",
        "to",
        "$",
        "35.1b",
    ]


def test_shingles_ngrams_and_short_text() -> None:
    assert shingles("a b c d", 3) == {("a", "b", "c"), ("b", "c", "d")}
    assert shingles("a b", 3) == {("a", "b")}
    assert shingles("", 2) == frozenset()
    with pytest.raises(ValueError):
        shingles("a", 0)


def test_jaccard() -> None:
    assert jaccard({1, 2}, {2, 3}) == pytest.approx(1 / 3)
    assert jaccard({1}, {1}) == 1.0
    assert jaccard(set(), {1}) == 0.0


def test_wire_copy_scores_above_080_and_rewrites_below() -> None:
    a = "nvidia beats estimates as data center revenue jumps 94%"
    assert copy_similarity(a, None, a + " (reuters)", None) >= 0.80
    b = "nvidia q3 earnings top wall street forecasts on ai chip demand"
    assert copy_similarity(a, None, b, None) < 0.2


def test_snippets_used_only_when_both_have_one() -> None:
    title = "apple to pay $490 million to settle shareholder lawsuit"
    snip = "apple inc agreed to pay $490 million to settle a class action lawsuit " * 3
    assert copy_similarity(title, snip, title, snip) == 1.0
    assert copy_similarity(title, snip, title, None) == 1.0  # falls back to titles
    other = "investors accused the company of hiding weak iphone demand in china " * 3
    assert copy_similarity(title, snip, title, other, n=3) < 0.80
