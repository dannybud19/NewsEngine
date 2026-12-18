"""Retention job: rollups, tier compaction and TTL emulation (ARCH 15) [D-12, O-12, O-38, O-46].

Runs once at start and every ``retention.interval_min`` (15) minutes with the injected clock's
``now``. Every step is idempotent, so running it twice, late, or after days off is safe.

```
 age:   0 ------- 14 d ------- 1 m ------- 3 m ------- 6 m ------- 12 m ------------> forever
 tier:  |   T0     |    T1      |    T2     |    T3     |    T4     |       T5
 price: ticks+1m   | 5m bars    | 1h bars   | 1d bars   | 1d bars   | 1d bars
 art.:  full       | -raw,-snippet,-embedding | stub    | stub      | stub      | stub
 story: full       | -price_path| -article_ids          | -outlet stats | -summary | stub
        (a story with no alert row drops its summary one tier earlier, at T3)
 alert: full       | -gate_trace| same      | -delivered| stub      | stub
 FOREVER at every tier: url (or sources[].url) + headline + one_line
```

Steps:
1. Rollups, each from the next finer resolution, from a stored watermark (``ingest_state``
   ``retention:rollup:<res>``) minus a small lookback, so a late tick or a half-built bucket
   is recomputed: ticks -> 1m -> 5m -> 1h -> 1d. Skipped while the store reports Mongo
   behind (partial reads must not overwrite complete bars); the watermark moves only once
   the bars are in Mongo (``DurableStore.flush``). Each coarser bar is built long before the
   finer one expires (1m 14 d, 5m 31 d, 1h 92 d; 1d forever), so no gap appears.
2. ``Store.compact()`` per kind per tier boundary with the plain field lists of
   :data:`TIER_FIELDS`; the store refuses forever fields (and Mongo's validators back that up).
3. ``Store.expire(now)``: Mongo TTL indexes do the deleting; the memory store emulates them.
4. A ``retention_runs`` document when the store keeps them (Mongo, TTL 90 days).

   Stories moving into T3 take two steps [O-74]: first the stories without any alert row
   (``skip_alerted=True``) also drop :data:`NON_ALERTED_T3_STORY_FIELDS` (the Claude
   ``summary``); then the rest, the alerted ones, move with the plain list and keep their
   summary until T4 (6 months). "Alerted" is read from the alert rows, interrupt or digest;
   ``Story.alerted_tier`` is never set. URL, headline and ``one_line`` stay at every tier.

The tier table lives here, not in ``store/``, so the store layer never imports it (O-38).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar
from newsengine.models import BarRes, IngestState, PriceBar, ny_date
from newsengine.prices.rollup import bars_to_bars, bucket_start, ticks_to_bars
from newsengine.store.base import TICK_TTL_DAYS, Store

log = get_logger(__name__)

# age at which a row moves INTO each tier (T1..T5)
TIER_AGES: Final[dict[int, timedelta]] = {
    1: timedelta(days=14),
    2: timedelta(days=31),
    3: timedelta(days=92),
    4: timedelta(days=183),
    5: timedelta(days=365),
}

# fields unset when a row moves INTO each tier; forever fields never appear here [D-12]
TIER_FIELDS: Final[dict[str, dict[int, tuple[str, ...]]]] = {
    "articles": {
        1: ("raw", "snippet", "embedding", "embedder"),
        2: (
            "flags",
            "relevance",
            "type_confidence",
            "syndicated_of",
            "content_hash",
            "versions",
            "provider_ids",
        ),
        3: (),
        4: (),
        5: (),
    },
    "stories": {
        1: ("price_path", "centroid"),
        2: ("article_ids",),
        3: ("weighted_outlets_30m", "tier1_outlets_30m"),
        4: ("summary",),
        5: (),
    },
    "alerts": {
        1: ("gate_trace",),
        2: (),
        3: ("delivered",),
        4: ("score", "priority", "deferred", "hourly_cap_exempt"),
        5: (),
    },
}

# extra fields a story WITHOUT an alert row drops when it moves into T3 [O-74, ARCH 15]
NON_ALERTED_T3_STORY_FIELDS: Final[tuple[str, ...]] = ("summary",)

# resolution -> (built from, how far back to recompute, oldest source data that still exists)
ROLLUPS: Final[list[tuple[BarRes, BarRes | None, timedelta, timedelta]]] = [
    (BarRes.M1, None, timedelta(minutes=10), timedelta(days=TICK_TTL_DAYS)),
    (BarRes.M5, BarRes.M1, timedelta(minutes=15), timedelta(days=14)),
    (BarRes.H1, BarRes.M5, timedelta(hours=2), timedelta(days=31)),
    (BarRes.D1, BarRes.H1, timedelta(days=2), timedelta(days=92)),
]
WATERMARK_PREFIX: Final[str] = "retention:rollup:"


@dataclass
class RetentionReport:
    started_at: datetime
    finished_at: datetime | None = None
    bars: dict[str, int] = field(default_factory=dict)
    compacted: dict[str, int] = field(default_factory=dict)
    expired: int = 0

    def as_doc(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "bars": dict(self.bars),
            "compacted": dict(self.compacted),
            "expired": self.expired,
        }


class RetentionJob:
    def __init__(
        self,
        store: Store,
        clock: Clock,
        calendar: MarketCalendar | None = None,
        symbols: Sequence[str] = (),
    ) -> None:
        self.store = store
        self.clock = clock
        self.calendar = calendar
        self.symbols = list(symbols)
        self.last: RetentionReport | None = None

    async def run(self, now: datetime | None = None) -> RetentionReport:
        now = now or self.clock.now()
        report = RetentionReport(started_at=now)
        for res, source, lookback, source_ttl in ROLLUPS:
            report.bars[res.value] = await self._rollup(now, res, source, lookback, source_ttl)
        for kind, tiers in TIER_FIELDS.items():
            total = 0
            for to_tier in sorted(tiers):
                if kind == "stories" and to_tier == 3:
                    total += await self.store.compact(
                        kind,
                        to_tier - 1,
                        to_tier,
                        now - TIER_AGES[to_tier],
                        [*tiers[to_tier], *NON_ALERTED_T3_STORY_FIELDS],
                        skip_alerted=True,
                    )
                total += await self.store.compact(
                    kind, to_tier - 1, to_tier, now - TIER_AGES[to_tier], list(tiers[to_tier])
                )
            report.compacted[kind] = total
        report.expired = await self.store.expire(now)
        report.finished_at = self.clock.now()
        record = getattr(self.store, "add_retention_run", None)
        if record is not None:
            await record(report.as_doc())
        self.last = report
        log.info(
            "retention.run",
            bars=report.bars,
            compacted=report.compacted,
            expired=report.expired,
        )
        return report

    async def _rollup(
        self,
        now: datetime,
        res: BarRes,
        source: BarRes | None,
        lookback: timedelta,
        source_ttl: timedelta,
    ) -> int:
        key = f"{WATERMARK_PREFIX}{res.value}"
        if not await self.store.ping():
            return 0  # Mongo behind: reads could be partial, so build nothing, keep the mark
        st = await self.store.get_ingest_state(key)
        oldest = now - source_ttl
        since = oldest
        if st is not None and st.watermark is not None:
            since = max(st.watermark - lookback, oldest)
        since = bucket_start(since, res)
        bars: list[PriceBar] = []
        for sym in self.symbols:
            if source is None:
                bars += ticks_to_bars(await self.store.ticks(sym, since, now), res)
            else:
                finer = await self.store.bars(sym, source.value, since, now)
                bars += bars_to_bars(finer, res)
        if res is BarRes.D1 and self.calendar is not None:
            cal = self.calendar
            bars = [b for b in bars if cal.is_trading_day(ny_date(b.t))]
        if not await self.store.ping():
            return 0  # a read went degraded midway: these bars may be partial, write none
        if bars:
            await self.store.upsert_bars(bars)
        flush = getattr(self.store, "flush", None)  # DurableStore: are the bars in Mongo?
        if flush is not None and not await flush():
            log.info("retention.watermark_held", res=res.value, reason="bars not in Mongo yet")
            return len(bars)
        await self.store.set_ingest_state(IngestState(key=key, watermark=now, last_success=now))
        return len(bars)
