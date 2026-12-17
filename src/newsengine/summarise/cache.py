"""Per-story summary cache and the replay summariser (ARCH 11, research 07 section 6).

Key: ``(story_id, story_version)``, where ``story_version`` hashes the story's article ids.
Re-summarise rules (re-summarising on move buckets was cut by O-46):

- same story, same version, a model result exists -> reuse it, zero API calls
- new articles joined but less than 10 min since the last model result -> reuse the last one
- the previous result was ``unsummarised`` (fallback) -> call again (the API may be back)
- entries older than 35 days are pruned (memory and kv) once per day, on ``put``
- the per-story daily cap (3) lives in :class:`BudgetGuard`; when it refuses, the service
  reuses the last model result for the story instead of the fallback

Entries are kept in memory and, when a :class:`LocalDB` is given, mirrored to its ``kv`` table
so a restart does not re-spend money on stories already explained.

:class:`CachedSummariser` is for replay (D-14, O-06): a recorded result on a hit, the template
fallback on a miss, never the API.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from newsengine.localdb import LocalDB
from newsengine.summarise.base import SummaryRequest, SummaryResult
from newsengine.summarise.fallback import HeadlineFallbackSummariser

_PREFIX = "summariser:cache"
KEEP_DAYS = 35


@dataclass(frozen=True)
class CacheEntry:
    story_id: str
    version: str
    result: SummaryResult
    at: datetime


class SummaryCache:
    def __init__(
        self,
        db: LocalDB | None = None,
        *,
        resummarise_after: timedelta = timedelta(minutes=10),
        keep: timedelta = timedelta(days=KEEP_DAYS),
    ) -> None:
        self._db = db
        self.resummarise_after = resummarise_after
        self.keep = keep
        self._exact: dict[tuple[str, str], CacheEntry] = {}
        self._latest: dict[str, CacheEntry] = {}
        self._pruned_on: date | None = None

    # ------------------------------------------------------------ persistence
    @staticmethod
    def _encode(e: CacheEntry) -> str:
        return json.dumps(
            {
                "story_id": e.story_id,
                "version": e.version,
                "at": e.at.isoformat(),
                "result": e.result.model_dump(mode="json"),
            }
        )

    @staticmethod
    def _decode(raw: str) -> CacheEntry:
        d = json.loads(raw)
        return CacheEntry(
            story_id=d["story_id"],
            version=d["version"],
            result=SummaryResult.model_validate(d["result"]),
            at=datetime.fromisoformat(d["at"]),
        )

    def _load(self, key: str) -> CacheEntry | None:
        if self._db is None:
            return None
        raw = self._db.kv_get(f"{_PREFIX}:{key}")
        return self._decode(raw) if raw is not None else None

    # ------------------------------------------------------------ API
    def get(self, story_id: str, version: str) -> CacheEntry | None:
        hit = self._exact.get((story_id, version))
        if hit is None and (hit := self._load(f"exact:{story_id}:{version}")) is not None:
            self._exact[(story_id, version)] = hit
        return hit

    def latest(self, story_id: str) -> CacheEntry | None:
        hit = self._latest.get(story_id)
        if hit is None and (hit := self._load(f"latest:{story_id}")) is not None:
            self._latest[story_id] = hit
        return hit

    def put(self, story_id: str, version: str, result: SummaryResult, at: datetime) -> None:
        if self._pruned_on != at.date():
            self._pruned_on = at.date()
            self.prune(at)
        entry = CacheEntry(story_id, version, result, at)
        self._exact[(story_id, version)] = entry
        self._latest[story_id] = entry
        if self._db is not None:
            raw = self._encode(entry)
            self._db.kv_set(f"{_PREFIX}:exact:{story_id}:{version}", raw)
            self._db.kv_set(f"{_PREFIX}:latest:{story_id}", raw)

    def prune(self, now: datetime) -> int:
        """Drop entries (memory and kv) older than ``keep``. Returns entries removed."""
        cutoff = now - self.keep
        self._exact = {k: e for k, e in self._exact.items() if e.at >= cutoff}
        self._latest = {k: e for k, e in self._latest.items() if e.at >= cutoff}
        if self._db is None:
            return 0
        removed = 0
        for key, raw in self._db.fetch_sync(
            "SELECT k, v FROM kv WHERE k LIKE ?", (f"{_PREFIX}:%",)
        ):
            try:
                old = self._decode(str(raw)).at < cutoff
            except (ValueError, KeyError):
                old = True  # unreadable entry: drop it
            if old:
                removed += self._db.execute_sync("DELETE FROM kv WHERE k = ?", (key,))
        return removed

    def lookup(self, req: SummaryRequest, now: datetime) -> SummaryResult | None:
        """A result to reuse instead of calling the API, or ``None`` to call."""
        exact = self.get(req.story_id, req.story_version)
        if exact is not None and exact.result.is_model_output:
            return exact.result
        last = self.latest(req.story_id)
        if (
            last is not None
            and last.result.is_model_output
            and now - last.at < self.resummarise_after
        ):
            return last.result
        return None

    def last_good(self, story_id: str) -> SummaryResult | None:
        last = self.latest(story_id)
        return last.result if last is not None and last.result.is_model_output else None


class CachedSummariser:
    """Replay summariser: recorded results by ``(story_id, story_version)``; template on a miss.
    It has no client at all, so it cannot call the API [O-06]."""

    def __init__(
        self,
        recorded: dict[tuple[str, str], SummaryResult],
        fallback: HeadlineFallbackSummariser | None = None,
    ) -> None:
        self._recorded = dict(recorded)
        self._fallback = fallback or HeadlineFallbackSummariser()
        self.hits = 0
        self.misses = 0

    async def summarise(self, req: SummaryRequest) -> SummaryResult:
        hit = self._recorded.get((req.story_id, req.story_version))
        if hit is not None:
            self.hits += 1
            return hit
        self.misses += 1
        return self._fallback.build(req, errors=("replay_miss",))
