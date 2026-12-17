"""Create (or print) the Atlas Vector Search index ``articles_embedding`` [O-22, D-11].

    python scripts/create_vector_index.py            # create it on the MONGODB_URI cluster
    python scripts/create_vector_index.py --print    # only print the JSON for the Atlas UI

Same as ``python -m newsengine db init --vector-index``. The index uses 1 of the 3 search
index slots on a free M0 cluster: 384 dimensions (MiniLM and the hashing embedder), cosine,
filters on ``tickers`` and ``published_at``. Until it is ready, ``similar()`` falls back to
ranking the recent embeddings in Python, so nothing breaks while it builds.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from newsengine.cli import db_init  # noqa: E402
from newsengine.config import load_settings  # noqa: E402
from newsengine.store.mongo import VECTOR_INDEX, vector_index_definition  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--print", action="store_true", help="print the index JSON and exit")
    p.add_argument("--dims", type=int, default=384, help="embedding dimensions (default 384)")
    p.add_argument("--config", type=Path, default=None)
    args = p.parse_args(argv)
    if args.print:
        print(json.dumps({"name": VECTOR_INDEX, **vector_index_definition(args.dims)}, indent=2))
        return 0
    return asyncio.run(db_init(load_settings(args.config), vector_index=True))


if __name__ == "__main__":
    sys.exit(main())
