"""The one ingest-state row whose cursor is a set, not a position: the news poller's memory
of URLs rejected for a future timestamp [O-60(a)].

It lives here, not in the poller, because the DurableStore has to merge it: a poller that
started while Mongo was down writes a new row from what it saw offline, and the warm-up
must add Mongo's older entries to that row instead of dropping them.
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Final

from newsengine.logging import get_logger
from newsengine.models import IngestState

log = get_logger(__name__)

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


def combine_rejects(
    current: IngestState | None, incoming: IngestState, now: datetime
) -> IngestState:
    """A delayed load or pending write cannot replace newer in-memory sightings."""
    merged: dict[str, datetime] = {}
    for state in (current, incoming):
        if state is not None:
            try:
                merged = merge_rejects(merged, parse_rejects(state.cursor))
            except ValueError:
                log.warning("store.reject_cursor_unreadable")
    prune_rejects(merged, now)
    latest = incoming
    if (
        current
        and current.last_success
        and (not incoming.last_success or current.last_success > incoming.last_success)
    ):
        latest = current
    return latest.model_copy(update={"cursor": dump_rejects(merged)})


class RejectWriter(ABC):
    """Serialize optional cursor writes outside ingestion for stores that perform I/O."""

    _reject_writer: asyncio.Task[None] | None = None
    _next_rejects: IngestState | None = None

    @abstractmethod
    async def _save_rejects(self, state: IngestState) -> None: ...

    def queue_rejects(self, state: IngestState) -> None:
        # Each snapshot includes all earlier sightings. Keep only the latest
        # behind an in-flight write, even when another poll finishes first.
        self._next_rejects = state
        if self._reject_writer is None or self._reject_writer.done():
            self._reject_writer = asyncio.create_task(self._write_rejects())

    async def _wait_for_rejects(self) -> None:
        while self._reject_writer is not None:
            # Private cancellation must not cancel the drainer. Shield still
            # propagates cancellation of the caller.
            await asyncio.shield(asyncio.gather(self._reject_writer, return_exceptions=True))
            if self._next_rejects is None:
                break
            self.queue_rejects(self._next_rejects)

    async def _write_rejects(self) -> None:
        while self._next_rejects is not None:
            state = self._next_rejects
            try:
                await self._save_rejects(state)
            except Exception as exc:
                # The poller retains the sightings and retries on its next poll.
                log.warning("store.reject_save_failed", error=type(exc).__name__)
            finally:
                if self._next_rejects is state:
                    self._next_rejects = None
