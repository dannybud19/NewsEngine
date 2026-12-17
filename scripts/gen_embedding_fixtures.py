"""Generate MiniLM fixture vectors for the semantic merge tests (research 04 s11.2) [O-19].

Run once on a machine that can download the model (the build box cannot reach Hugging Face):

    pip install -e ".[ml]"
    python scripts/gen_embedding_fixtures.py

It embeds every headline in tests/unit/cluster/merge_cases.py exactly as the clusterer does
(``embed_text(title_norm, snippet=None)``) and writes
tests/fixtures/embeddings/minilm_merge_cases.json. Commit that file: the ``needs_model``
tests then run everywhere (tests/conftest.py stops skipping them once it exists).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from tests.unit.cluster.merge_cases import all_texts  # noqa: E402

from newsengine.cluster.embedder import MINILM_MODEL, MiniLMEmbedder, embed_text  # noqa: E402
from newsengine.models import sha1_hex  # noqa: E402
from newsengine.news.normalise import normalise_title  # noqa: E402

OUT = REPO / "tests" / "fixtures" / "embeddings" / "minilm_merge_cases.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    if not MiniLMEmbedder.available():
        print("sentence-transformers is not installed: pip install -e '.[ml]'", file=sys.stderr)
        return 1
    texts = [embed_text(normalise_title(h)[0], None) for h in all_texts()]
    vectors = MiniLMEmbedder().encode(texts)
    data = {
        "name": "minilm",
        "model": MINILM_MODEL,
        "dim": int(vectors.shape[1]),
        "texts": dict(zip((sha1_hex(t) for t in texts), texts, strict=True)),
        "vectors": {
            sha1_hex(t): [round(float(x), 6) for x in v]
            for t, v in zip(texts, vectors, strict=True)
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {len(texts)} vectors to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
