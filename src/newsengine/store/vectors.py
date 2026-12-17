"""Cosine ranking shared by every store, so all backends return the same candidates [O-22].

``InMemoryStore.similar()`` always uses it; ``MongoStore.similar()`` uses it when the Atlas
vector index is missing (and to re-sort ``$vectorSearch`` hits the same way). The order is
score descending, then article id, so ties break identically everywhere.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

from newsengine.models import Article


def check_query(vector: Sequence[float]) -> np.ndarray:
    """The query must be a finite, non-zero 1-d vector (ValueError otherwise)."""
    q = np.asarray(vector, dtype=np.float64)
    if q.ndim != 1 or not np.all(np.isfinite(q)):
        raise ValueError("query vector must be a finite 1-d vector")
    if float(np.linalg.norm(q)) == 0.0:
        raise ValueError("query vector has zero length")
    return q


def rank_by_cosine(
    articles: Sequence[Article], vector: Sequence[float], k: int
) -> list[tuple[Article, float]]:
    """Top ``k`` of ``articles`` by cosine similarity to ``vector``.

    Articles without an embedding, with a non-finite one, or with a zero one never match.
    Raises ValueError when no stored vector has the query's number of dimensions."""
    if k <= 0:
        return []
    q = check_query(vector)
    q_norm = float(np.linalg.norm(q))
    candidates = [a for a in articles if a.embedding and all(math.isfinite(x) for x in a.embedding)]
    if not candidates:
        return []
    dims = {len(a.embedding or ()) for a in candidates}
    candidates = [a for a in candidates if len(a.embedding or ()) == q.shape[0]]
    if not candidates:
        raise ValueError(f"query has {q.shape[0]} dims, stored vectors have {sorted(dims)}")
    mat = np.asarray([a.embedding for a in candidates], dtype=np.float64)
    norms = np.linalg.norm(mat, axis=1)
    safe = np.where(norms == 0.0, 1.0, norms)
    scores = (mat @ q) / (safe * q_norm)
    scored = [(a, float(s)) for a, s, n in zip(candidates, scores, norms, strict=True) if n > 0.0]
    scored.sort(key=lambda pair: (-pair[1], pair[0].id))
    return scored[:k]
