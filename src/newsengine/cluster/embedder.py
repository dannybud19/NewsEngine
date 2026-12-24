"""Embedders for the clusterer (ARCH 9.5) [O-19, O-31, O-46, research 04 s5.1, s5.2].

- ``Embedder`` protocol: ``name`` (picks thresholds from config), ``dim``, ``semantic``
  (False = lexical mode: layer 3b is skipped), ``encode(texts)`` returning L2-normalised rows.
- ``HashingEmbedder``: pure numpy, deterministic across processes (blake2b, not ``hash()``);
  hashed word 1-2 grams and char 3-5 grams with TF weights. Lexical, so ``semantic=False``.
- ``MiniLMEmbedder``: all-MiniLM-L6-v2 through the optional ``ml`` extra
  (sentence-transformers), loaded lazily on first use.
- ``FixtureEmbedder``: vectors stored in a JSON file keyed by ``sha1(text)``, generated once on
  a machine that has the model (``scripts/gen_embedding_fixtures.py``).
- ``make_embedder(cfg)``: ``minilm`` without the extra falls back to ``HashingEmbedder`` with
  one warning (D-02: degrade, never crash). The potion/Model2Vec embedder is cut (O-46).
"""

from __future__ import annotations

import hashlib
import importlib.util
import itertools
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import numpy as np

from newsengine.config import ClusteringSettings
from newsengine.logging import get_logger
from newsengine.models import sha1_hex

log = get_logger(__name__)

MINILM_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DEFAULT_DIM = 384
_WORD = re.compile(r"[a-z0-9]+(?:[.,'][a-z0-9]+)*%?")


@runtime_checkable
class Embedder(Protocol):
    name: str
    dim: int
    semantic: bool

    def encode(self, texts: Sequence[str]) -> np.ndarray: ...


def embed_text(title_norm: str, snippet: str | None, snippet_chars: int = 300) -> str:
    """What gets embedded: ``title_norm + ". " + snippet[:300]`` (research 04 s5.1)."""
    snip = (snippet or "").strip()[:snippet_chars]
    return f"{title_norm}. {snip}" if snip else title_norm


def l2_normalise(mat: np.ndarray) -> np.ndarray:
    m = np.asarray(mat, dtype=np.float64)
    if m.ndim == 1:
        m = m.reshape(1, -1)
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return np.asarray(m / np.where(norms == 0.0, 1.0, norms))


class HashingEmbedder:
    """Deterministic feature hashing: word 1-2 grams and char 3-5 grams, TF weights."""

    semantic = False

    def __init__(self, dim: int = DEFAULT_DIM) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        self.dim = dim
        self.name = "hashing"

    def _features(self, text: str) -> list[str]:
        t = text.lower()
        words = _WORD.findall(t)
        feats = [f"w:{w}" for w in words]
        feats += [f"b:{a} {b}" for a, b in itertools.pairwise(words)]
        joined = f" {' '.join(words)} "
        for n in (3, 4, 5):
            feats += [f"c{n}:{joined[i : i + n]}" for i in range(max(len(joined) - n + 1, 0))]
        return feats

    def _vector(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float64)
        for f in self._features(text):
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
            v[h % self.dim] += 1.0 if (h >> 63) & 1 == 0 else -1.0
        return v

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float64)
        return l2_normalise(np.stack([self._vector(t) for t in texts]))


class MiniLMEmbedder:
    """all-MiniLM-L6-v2 via sentence-transformers (extra ``ml``). Loaded on first encode."""

    semantic = True

    def __init__(self, model_name: str = MINILM_MODEL, device: str = "cpu") -> None:
        self.name = "minilm"
        self.dim = DEFAULT_DIM
        self.model_name = model_name
        self.device = device
        self._model: Any = None

    @staticmethod
    def available() -> bool:
        return importlib.util.find_spec("sentence_transformers") is not None

    def _load(self) -> Any:
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_name, device=self.device)
            log.info("cluster.embedder_loaded", model=self.model_name)
        return self._model

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float64)
        out = self._load().encode(list(texts), normalize_embeddings=True, convert_to_numpy=True)
        return l2_normalise(np.asarray(out, dtype=np.float64))


class FixtureEmbedder:
    """Stored vectors keyed by ``sha1(text)``. JSON shape::

        {"name": "minilm", "model": "...", "dim": 384, "vectors": {"<sha1>": [...]}}

    ``name`` picks the thresholds (vectors made by MiniLM use MiniLM's). An unknown text is a
    test bug, so it raises ``KeyError`` rather than guessing.
    """

    semantic = True

    def __init__(self, path: str | Path | None = None, *, data: dict[str, Any] | None = None):
        if data is None:
            if path is None:
                raise ValueError("FixtureEmbedder needs a path or data")
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        vectors = {str(k): np.asarray(v, dtype=np.float64) for k, v in data["vectors"].items()}
        dims = {v.shape[0] for v in vectors.values()}
        if len(dims) > 1:
            raise ValueError(f"fixture vectors have mixed dims {sorted(dims)}")
        self.dim = int(data.get("dim") or (dims.pop() if dims else DEFAULT_DIM))
        self.name = str(data.get("name", "minilm"))
        self._vectors = vectors

    @classmethod
    def from_texts(
        cls, mapping: dict[str, Sequence[float]], name: str = "fixture"
    ) -> FixtureEmbedder:
        """Build from ``{text: vector}`` (tests)."""
        return cls(
            data={"name": name, "vectors": {sha1_hex(t): list(v) for t, v in mapping.items()}}
        )

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float64)
        rows = []
        for t in texts:
            key = sha1_hex(t)
            if key not in self._vectors:
                raise KeyError(f"no fixture vector for text {t!r}")
            rows.append(self._vectors[key])
        return l2_normalise(np.stack(rows))


def make_embedder(cfg: ClusteringSettings) -> Embedder:
    """The configured embedder; ``minilm`` without the ``ml`` extra falls back to hashing."""
    choice = cfg.embedder.lower()
    if choice == "hashing":
        return HashingEmbedder()
    if choice == "fixture":
        if not cfg.fixture_path:
            raise ValueError("clustering.embedder='fixture' needs clustering.fixture_path")
        return FixtureEmbedder(cfg.fixture_path)
    if choice == "minilm":
        if MiniLMEmbedder.available():
            return MiniLMEmbedder()
        log.warning(
            "cluster.embedder_fallback",
            wanted="minilm",
            using="hashing",
            reason="sentence-transformers not installed, which is the normal setup",
            mode="lexical",
        )
        return HashingEmbedder()
    raise ValueError(f"unknown embedder {cfg.embedder!r} (minilm | hashing | fixture)")
