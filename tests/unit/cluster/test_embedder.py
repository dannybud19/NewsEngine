"""Embedders (BUILD_PLAN P5) [O-19, O-46, research 04 s5.2]."""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from structlog.testing import capture_logs

from newsengine.cluster.embedder import (
    Embedder,
    FixtureEmbedder,
    HashingEmbedder,
    MiniLMEmbedder,
    embed_text,
    make_embedder,
)
from newsengine.config import ClusteringSettings
from newsengine.models import sha1_hex


def test_hashing_deterministic_and_normalised() -> None:
    texts = ["nvidia beats estimates", "apple q1 results beat estimates", ""]
    a = HashingEmbedder().encode(texts)
    b = HashingEmbedder().encode(texts)
    assert a.shape == (3, 384)
    np.testing.assert_array_equal(a, b)
    norms = np.linalg.norm(a, axis=1)
    np.testing.assert_allclose(norms[:2], 1.0)
    assert norms[2] == 0.0  # empty text stays a zero row, never NaN
    # deterministic across processes: blake2b, not the salted built-in hash()
    assert (
        a[0, :8].round(6).tolist() == HashingEmbedder().encode([texts[0]])[0, :8].round(6).tolist()
    )
    emb: Embedder = HashingEmbedder(dim=64)
    assert emb.semantic is False and emb.dim == 64 and emb.name == "hashing"
    assert emb.encode([]).shape == (0, 64)


def test_hashing_is_lexical() -> None:
    v = HashingEmbedder().encode(
        ["nvidia stock rises 3%", "nvidia stock rises 3% today", "apple faces eu fine"]
    )
    assert float(v[0] @ v[1]) > float(v[0] @ v[2])


def test_hashing_rejects_bad_dim() -> None:
    with pytest.raises(ValueError):
        HashingEmbedder(dim=0)


def test_embed_text_uses_title_and_snippet_prefix() -> None:
    assert embed_text("nvidia beats", None) == "nvidia beats"
    assert embed_text("nvidia beats", "x" * 500) == "nvidia beats. " + "x" * 300
    assert embed_text("t", "  ", 10) == "t"


def test_missing_model_falls_back_with_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(MiniLMEmbedder, "available", staticmethod(lambda: False))
    with capture_logs() as logs:
        emb = make_embedder(ClusteringSettings(embedder="minilm"))
    assert isinstance(emb, HashingEmbedder)
    assert emb.semantic is False
    warnings = [e for e in logs if e["event"] == "cluster.embedder_fallback"]
    assert len(warnings) == 1 and warnings[0]["log_level"] == "warning"


def test_make_embedder_choices(tmp_path: Path) -> None:
    assert isinstance(make_embedder(ClusteringSettings(embedder="hashing")), HashingEmbedder)
    path = tmp_path / "v.json"
    path.write_text(json.dumps({"name": "minilm", "dim": 2, "vectors": {sha1_hex("a"): [3, 4]}}))
    fx = make_embedder(ClusteringSettings(embedder="fixture", fixture_path=str(path)))
    assert isinstance(fx, FixtureEmbedder) and fx.semantic and fx.name == "minilm"
    np.testing.assert_allclose(fx.encode(["a"]), [[0.6, 0.8]])
    with pytest.raises(ValueError):
        make_embedder(ClusteringSettings(embedder="fixture"))
    with pytest.raises(ValueError):
        make_embedder(ClusteringSettings(embedder="potion"))  # cut by O-46


def test_fixture_embedder_unknown_text_and_bad_data() -> None:
    fx = FixtureEmbedder.from_texts({"x": [1.0, 0.0]})
    assert fx.encode([]).shape == (0, 2)
    with pytest.raises(KeyError):
        fx.encode(["never stored"])
    with pytest.raises(ValueError):
        FixtureEmbedder(data={"vectors": {"a": [1.0], "b": [1.0, 2.0]}})
    with pytest.raises(ValueError):
        FixtureEmbedder()


def test_minilm_wrapper_with_stub_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrapper itself, against a stub sentence_transformers (no download)."""
    calls: dict[str, Any] = {}

    class StubModel:
        def __init__(self, name: str, device: str) -> None:
            calls["init"] = (name, device)

        def encode(self, texts: list[str], **kw: Any) -> np.ndarray:
            calls["kw"] = kw
            return np.ones((len(texts), 384)) * 2.0

    stub = types.ModuleType("sentence_transformers")
    stub.SentenceTransformer = StubModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", stub)
    emb = MiniLMEmbedder()
    assert emb.semantic and emb.name == "minilm" and emb.dim == 384
    assert emb.encode([]).shape == (0, 384)
    assert "init" not in calls  # lazy
    out = emb.encode(["a", "b"])
    np.testing.assert_allclose(np.linalg.norm(out, axis=1), 1.0)
    assert calls["init"][0].endswith("all-MiniLM-L6-v2")
    assert calls["kw"]["normalize_embeddings"] is True
    emb.encode(["c"])  # model is reused
    monkeypatch.setattr(MiniLMEmbedder, "available", staticmethod(lambda: True))
    assert isinstance(make_embedder(ClusteringSettings(embedder="minilm")), MiniLMEmbedder)


@pytest.mark.needs_model
def test_real_minilm_paraphrase_scores_high() -> None:
    """Runs only on a machine with the model (``NE_RUN_MODEL_TESTS=1`` and the ml extra)."""
    pytest.importorskip("sentence_transformers")
    if os.environ.get("NE_RUN_MODEL_TESTS") != "1":
        pytest.skip("set NE_RUN_MODEL_TESTS=1 to load the real model")
    v = MiniLMEmbedder().encode(
        [
            "microsoft ceo satya nadella to step down",
            "satya nadella stepping down as microsoft chief executive",
        ]
    )
    assert float(v[0] @ v[1]) > 0.62


def test_fixture_script_keys_match_what_the_clusterer_embeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """scripts/gen_embedding_fixtures.py with a stub model: every merge-case headline can then be
    encoded by FixtureEmbedder, so the needs_model tests will find their vectors."""
    import importlib.util as iu

    from newsengine.news.normalise import normalise_title
    from tests.conftest import REPO_ROOT
    from tests.unit.cluster.merge_cases import all_texts

    class StubModel:
        def __init__(self, name: str, device: str) -> None:
            pass

        def encode(self, texts: list[str], **kw: Any) -> np.ndarray:
            return HashingEmbedder().encode(texts)

    stub = types.ModuleType("sentence_transformers")
    stub.SentenceTransformer = StubModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", stub)
    monkeypatch.setattr(MiniLMEmbedder, "available", staticmethod(lambda: True))
    spec = iu.spec_from_file_location("gen_fx", REPO_ROOT / "scripts" / "gen_embedding_fixtures.py")
    assert spec is not None and spec.loader is not None
    mod = iu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = tmp_path / "fx.json"
    assert mod.main(["--out", str(out)]) == 0
    fx = FixtureEmbedder(out)
    texts = [embed_text(normalise_title(h)[0], None) for h in all_texts()]
    assert fx.encode(texts).shape == (len(texts), 384)
    monkeypatch.setattr(MiniLMEmbedder, "available", staticmethod(lambda: False))
    assert mod.main(["--out", str(out)]) == 1
