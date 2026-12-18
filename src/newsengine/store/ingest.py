"""The one ingest-state row whose cursor is a set, not a position: the news poller's memory
of URLs rejected for a future timestamp [O-60(a)].

It lives here, not in the poller, because the DurableStore has to merge it: a poller that
started while Mongo was down writes a new row from what it saw offline, and the warm-up
must add Mongo's older entries to that row instead of dropping them.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Final

FUTURE_REJECTS_KEY: Final = "poller:future_rejects"
FUTURE_REJECT_TTL: Final = timedelta(days=30)
FUTURE_REJECT_MAX: Final = 5000


def parse_rejects(cursor: str | None) -> dict[str, datetime]:
    """url key -> when it was last seen rejected. Raises ValueError on a damaged cursor."""
    if not cursor:
        return {}
    try:
        raw = json.loads(cursor)
        rejects = {str(k): datetime.fromisoformat(v) for k, v in raw.items()}
        if any(t.tzinfo is None for t in rejects.values()):
            raise ValueError("missing timezone in future-reject cursor")
        return rejects
    except (TypeError, AttributeError) as exc:
        raise ValueError(f"bad future-reject cursor: {exc}") from exc


def dump_rejects(rejects: dict[str, datetime]) -> str:
    return json.dumps({k: rejects[k].isoformat() for k in sorted(rejects)})


def prune_rejects(rejects: dict[str, datetime], now: datetime) -> None:
    """Apply the same bounds during polling, warm-up and outbox replay."""
    for key in [k for k, seen in rejects.items() if now - seen > FUTURE_REJECT_TTL]:
        del rejects[key]
    if len(rejects) > FUTURE_REJECT_MAX:
        for key in sorted(rejects, key=lambda k: (rejects[k], k))[:-FUTURE_REJECT_MAX]:
            del rejects[key]


def merge_rejects(a: dict[str, datetime], b: dict[str, datetime]) -> dict[str, datetime]:
    """Union of both memories; a URL in both keeps its later sighting."""
    out = dict(a)
    for k, seen in b.items():
        if k not in out or seen > out[k]:
            out[k] = seen
    return out
