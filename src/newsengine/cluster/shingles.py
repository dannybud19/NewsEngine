"""Word shingles and Jaccard for layer 2, the syndicated-copy check (research 04 s4) [O-17].

Exact Jaccard on Python sets: at our volume (hundreds of items a day for 5 tickers) this costs
microseconds, so MinHash/SimHash add nothing yet (research 04 s4).
"""

from __future__ import annotations

import re
from collections.abc import Set

_TOKEN = re.compile(r"[a-z0-9]+(?:[.,'][a-z0-9]+)*%?|\$")

Shingle = tuple[str, ...]


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def shingles(text: str, n: int) -> frozenset[Shingle]:
    """Word ``n``-grams of ``text``. A text shorter than ``n`` words is one shingle."""
    if n <= 0:
        raise ValueError("n must be positive")
    words = tokens(text)
    if not words:
        return frozenset()
    if len(words) < n:
        return frozenset({tuple(words)})
    return frozenset(tuple(words[i : i + n]) for i in range(len(words) - n + 1))


def jaccard(a: Set[object], b: Set[object]) -> float:
    """``|a & b| / |a | b|``; two empty sets score 0 (nothing to compare)."""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def copy_similarity(
    title_a: str, snippet_a: str | None, title_b: str, snippet_b: str | None, n: int = 3
) -> float:
    """Layer 2 score: word ``n``-grams of title + first 400 snippet chars when both items have a
    snippet, else word 2-grams of the titles alone (research 04 s4)."""
    if snippet_a and snippet_b:
        return jaccard(
            shingles(f"{title_a} {snippet_a[:400]}", n), shingles(f"{title_b} {snippet_b[:400]}", n)
        )
    return jaccard(shingles(title_a, 2), shingles(title_b, 2))
