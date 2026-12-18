"""The one ingest-state row whose cursor is a set, not a position: the news poller's memory
of URLs rejected for a future timestamp [O-60(a)].

It lives here, not in the poller, because the DurableStore has to merge it: a poller that
started while Mongo was down writes a new row from what it saw offline, and the warm-up
must add Mongo's older entries to that row instead of dropping them.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Final

FUTURE_REJECTS_KEY: Final = "poller:future_rejects"


def parse_rejects(cursor: str | None) -> dict[str, datetime]:
    """url key -> when it was last seen rejected. Raises ValueError on a damaged cursor."""
    if not cursor:
        return {}
    try:
        raw = json.loads(cursor)
        return {str(k): datetime.fromisoformat(v) for k, v in raw.items()}
    except (TypeError, AttributeError) as exc:
        raise ValueError(f"bad future-reject cursor: {exc}") from exc


def dump_rejects(rejects: dict[str, datetime]) -> str:
    return json.dumps({k: rejects[k].isoformat() for k in sorted(rejects)})


def merge_rejects(a: dict[str, datetime], b: dict[str, datetime]) -> dict[str, datetime]:
    """Union of both memories; a URL in both keeps its later sighting."""
    out = dict(a)
    for k, seen in b.items():
        if k not in out or seen > out[k]:
            out[k] = seen
    return out
