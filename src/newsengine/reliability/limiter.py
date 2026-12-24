"""Rate limits and daily quotas per provider (ARCH 6) [O-08, O-26, O-38, O-46].

- :class:`ProviderLimiter` paces calls with ``aiolimiter`` at about 80% of a provider's free
  limit. aiolimiter reads the event loop clock, which a fake clock cannot drive, so under anything
  other than :class:`SystemClock` it is a pass-through (replay answers from disk; no provider
  limit applies). Quota counting still runs in replay.
- :class:`QuotaCounter` counts calls per provider per UTC day in :class:`LocalDB`, so a restart
  does not reset it, and keeps a 10% reserve for backfill and on-demand calls. Counting never
  fails a call: on a full disk the counts stay in memory until a write works again.
"""

from __future__ import annotations

import sqlite3
from types import TracebackType

from aiolimiter import AsyncLimiter

from newsengine.clock import Clock, SystemClock
from newsengine.localdb import LocalDB
from newsengine.logging import get_logger

log = get_logger(__name__)


class ProviderLimiter:
    """``async with limiter:`` before each provider call."""

    def __init__(self, rate: float, period: float, clock: Clock) -> None:
        self.rate = rate
        self.period = period
        self.live = isinstance(clock, SystemClock)
        self._limiter: AsyncLimiter | None = None  # created inside the running loop

    @classmethod
    def per_minute(cls, per_minute: float, clock: Clock) -> ProviderLimiter:
        return cls(per_minute, 60.0, clock)

    def _get(self) -> AsyncLimiter:
        if self._limiter is None:
            self._limiter = AsyncLimiter(self.rate, self.period)
        return self._limiter

    def has_capacity(self) -> bool:
        return True if not self.live else self._get().has_capacity()

    async def __aenter__(self) -> None:
        if self.live:
            await self._get().acquire()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


class QuotaCounter:
    """Calls used today (UTC) for one provider, persisted in ``localdb``.

    Normal calls stop at ``daily_limit * (1 - reserve_pct)``; calls made with
    ``reserve_ok=True`` (backfill, enrichment) may use the reserve up to the full limit.
    ``daily_limit=None`` means unlimited (still counted).
    """

    def __init__(
        self,
        localdb: LocalDB,
        provider: str,
        daily_limit: int | None,
        reserve_pct: float = 0.10,
        *,
        clock: Clock,
    ) -> None:
        if not 0.0 <= reserve_pct < 1.0:
            raise ValueError("reserve_pct must be in [0, 1)")
        self._db = localdb
        self.provider = provider
        self.daily_limit = daily_limit
        self.reserve_pct = reserve_pct
        self._clock = clock
        self._stored: tuple[str, int] = ("", 0)  # last count read from the DB, and its day
        self._unsaved: tuple[str, int] = ("", 0)  # calls the DB could not take
        self._db_ok = True

    def _db_state(self, exc: sqlite3.Error | None) -> None:
        if (exc is None) != self._db_ok:  # state changes only
            self._db_ok = exc is None
            if exc is None:
                log.info("quota.counter_recovered", provider=self.provider)
            else:
                log.warning("quota.counter_failed", provider=self.provider, detail=str(exc))

    def _unsaved_on(self, day: str) -> int:
        return self._unsaved[1] if self._unsaved[0] == day else 0

    def _today(self) -> str:
        return self._clock.now().date().isoformat()  # Clock.now() is UTC, so this is a UTC day

    @property
    def used(self) -> int:
        """Read from the DB each time (microseconds), so two counters never disagree."""
        day = self._today()
        try:
            rows = self._db.fetch_sync(
                "SELECT used FROM quota WHERE provider = ? AND day = ?", (self.provider, day)
            )
            self._stored = (day, int(rows[0][0]) if rows else 0)
        except sqlite3.Error as exc:
            self._db_state(exc)
        stored = self._stored[1] if self._stored[0] == day else 0
        return stored + self._unsaved_on(day)

    @property
    def normal_limit(self) -> int | None:
        if self.daily_limit is None:
            return None
        return int(self.daily_limit * (1.0 - self.reserve_pct))

    @property
    def left(self) -> int | None:
        """Calls left today including the reserve (None when unlimited)."""
        if self.daily_limit is None:
            return None
        return max(0, self.daily_limit - self.used)

    def has_room(self, n: int = 1, *, reserve_ok: bool = False) -> bool:
        limit = self.daily_limit if reserve_ok else self.normal_limit
        return limit is None or self.used + n <= limit

    def refund(self, n: int = 1) -> None:
        """Give back ``n`` calls (attempts the network gate later judged "offline", O-43)."""
        day = self._today()
        unsaved = min(n, self._unsaved_on(day))
        if unsaved:
            self._unsaved = (day, self._unsaved_on(day) - unsaved)
        if n == unsaved:
            return
        try:
            self._db.execute_sync(
                "UPDATE quota SET used = MAX(0, used - ?) WHERE provider = ? AND day = ?",
                (n - unsaved, self.provider, day),
            )
        except sqlite3.Error as exc:  # the count stays a little high, which is the safe side
            self._db_state(exc)

    def try_consume(self, n: int = 1, *, reserve_ok: bool = False) -> bool:
        if not self.has_room(n, reserve_ok=reserve_ok):
            return False
        day = self._today()
        total = n + self._unsaved_on(day)
        try:
            self._db.execute_sync(
                "INSERT INTO quota (provider, day, used) VALUES (?, ?, ?) "
                "ON CONFLICT(provider, day) DO UPDATE SET used = used + excluded.used",
                (self.provider, day, total),
            )
            self._unsaved = (day, 0)
            self._db_state(None)
        except sqlite3.Error as exc:
            self._unsaved = (day, total)
            self._db_state(exc)
        return True
