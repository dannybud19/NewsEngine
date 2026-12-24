"""Spend guard for Claude calls (ARCH 11) [O-03, O-28, D-13].

Four caps, all persisted in the local SQLite ``kv`` table so a restart keeps the counts:

| Cap | Default | Refusal reason |
|---|---|---|
| calls per UTC day | 30 | ``calls_per_day`` |
| dollars per UTC day | $0.50 | ``usd_per_day`` |
| dollars per UTC month | $8.00 | ``usd_per_month`` |
| calls per story per UTC day | 3 | ``per_story_per_day`` |

Concurrency-safe by reservation (PR #14 review): :meth:`BudgetGuard.reserve` checks every cap
and, in the same synchronous step (no ``await`` in between, so no other task can interleave),
counts the call and an estimated cost against the day and month in which the call STARTS.
:meth:`settle` later swaps the estimate for the real cost (on the same day/month keys);
:meth:`release` undoes a reservation whose call was never sent. A failed call keeps its call
slot (a request was made) but its dollar estimate is returned.

Days and months are UTC, matching Anthropic's own spend-cap reset (00:00 UTC on the 1st).
Day keys older than ``keep_days`` (35) are pruned once per UTC day.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from newsengine.clock import Clock
from newsengine.config import SummariserSettings
from newsengine.localdb import LocalDB
from newsengine.summarise.base import Usage

BudgetReason = Literal["calls_per_day", "usd_per_day", "usd_per_month", "per_story_per_day"]
_PREFIX = "summariser:budget"
KEEP_DAYS = 35


def cost_usd(input_tokens: int, output_tokens: int, prices_per_mtok: dict[str, float]) -> float:
    return (
        input_tokens * prices_per_mtok.get("input", 0.0)
        + output_tokens * prices_per_mtok.get("output", 0.0)
    ) / 1_000_000


@dataclass
class Reservation:
    """One reserved call: the keys it was counted under and the dollars held for it."""

    day: str
    month: str
    story_id: str | None
    held_usd: float
    open: bool = True


class BudgetGuard:
    def __init__(
        self,
        localdb: LocalDB,
        clock: Clock,
        cfg: SummariserSettings,
        *,
        keep_days: int = KEEP_DAYS,
        prefix: str = _PREFIX,
    ) -> None:
        self._db = localdb
        self._clock = clock
        self.cfg = cfg
        self.keep_days = keep_days
        self._prefix = prefix  # own daily counts; the month is one sum for all of them
        self._lock = threading.Lock()
        self._pruned_on: str | None = None

    # ------------------------------------------------------------ keys
    def _day(self) -> str:
        return self._clock.now().strftime("%Y-%m-%d")

    def _month(self) -> str:
        return self._clock.now().strftime("%Y-%m")

    def _key(self, key: str) -> str:
        return f"{_PREFIX if key.startswith('usd_month:') else self._prefix}:{key}"

    def _get(self, key: str) -> float:
        v = self._db.kv_get(self._key(key))
        return float(v) if v is not None else 0.0

    def _add(self, key: str, amount: float) -> None:
        self._db.kv_set(self._key(key), repr(max(0.0, self._get(key) + amount)))

    # ------------------------------------------------------------ reads
    def calls_today(self) -> int:
        return int(self._get(f"calls:{self._day()}"))

    def usd_today(self) -> float:
        return self._get(f"usd:{self._day()}")

    def usd_month(self) -> float:
        return self._get(f"usd_month:{self._month()}")

    def story_calls_today(self, story_id: str) -> int:
        return int(self._get(f"story:{self._day()}:{story_id}"))

    @property
    def estimate_usd(self) -> float:
        """Dollars held per call until it settles: a typical prompt plus a full output."""
        return cost_usd(
            self.cfg.estimate_input_tokens, self.cfg.max_tokens, self.cfg.prices_per_mtok
        )

    # ------------------------------------------------------------ guard
    def allow(self, story_id: str | None = None) -> Literal[True] | BudgetReason:
        """``True`` if one more call fits every cap now, else the first cap hit. Read only:
        use :meth:`reserve` to actually take the slot."""
        if self.calls_today() >= self.cfg.max_calls_per_day:
            return "calls_per_day"
        if self.usd_today() >= self.cfg.daily_budget_usd:
            return "usd_per_day"
        if self.usd_month() >= self.cfg.monthly_budget_usd:
            return "usd_per_month"
        if story_id is not None and self.story_calls_today(story_id) >= (
            self.cfg.max_per_story_per_day
        ):
            return "per_story_per_day"
        return True

    def reserve(self, story_id: str | None = None) -> Reservation | BudgetReason:
        """Check every cap and take the slot in one step (counted on the start day/month)."""
        with self._lock:
            self._maybe_prune()
            why = self.allow(story_id)
            if why is not True:
                return why
            res = Reservation(self._day(), self._month(), story_id, self.estimate_usd)
            self._add(f"calls:{res.day}", 1)
            self._add(f"usd:{res.day}", res.held_usd)
            self._add(f"usd_month:{res.month}", res.held_usd)
            if story_id is not None:
                self._add(f"story:{res.day}:{story_id}", 1)
            return res

    def settle(self, res: Reservation, usage: Usage | None) -> float:
        """Replace the held estimate with the real cost (``None`` = the call failed with no
        usage: the call slot stays counted, the dollars go back). Returns dollars charged."""
        with self._lock:
            if not res.open:
                return 0.0
            res.open = False
            spent = self.cost_of(usage)
            delta = spent - res.held_usd
            self._add(f"usd:{res.day}", delta)
            self._add(f"usd_month:{res.month}", delta)
            return spent

    def release(self, res: Reservation) -> None:
        """Undo a reservation whose call was never sent."""
        with self._lock:
            if not res.open:
                return
            res.open = False
            self._add(f"calls:{res.day}", -1)
            self._add(f"usd:{res.day}", -res.held_usd)
            self._add(f"usd_month:{res.month}", -res.held_usd)
            if res.story_id is not None:
                self._add(f"story:{res.day}:{res.story_id}", -1)

    def cost_of(self, usage: Usage | None) -> float:
        """Dollars for ``usage``: from tokens x price table, or the usage's own figure when it
        carries no tokens (fakes)."""
        if usage is None:
            return 0.0
        if usage.input_tokens or usage.output_tokens:
            return cost_usd(usage.input_tokens, usage.output_tokens, self.cfg.prices_per_mtok)
        return usage.cost_usd

    def record(self, usage: Usage | None = None, *, story_id: str | None = None) -> float:
        """Count one already-finished call and its cost (no reservation). Returns dollars."""
        with self._lock:
            spent = self.cost_of(usage)
            self._add(f"calls:{self._day()}", 1)
            self._add(f"usd:{self._day()}", spent)
            self._add(f"usd_month:{self._month()}", spent)
            if story_id is not None:
                self._add(f"story:{self._day()}:{story_id}", 1)
            return spent

    # ------------------------------------------------------------ housekeeping
    def _maybe_prune(self) -> None:
        today = self._day()
        if self._pruned_on != today:
            self._pruned_on = today
            self.prune()

    def prune(self) -> int:
        """Delete day keys older than ``keep_days`` and month keys older than that month.
        Returns the number of keys removed."""
        cutoff = self._clock.now().date() - timedelta(days=self.keep_days)
        cutoff_month = cutoff.strftime("%Y-%m")
        rows = self._db.fetch_sync("SELECT k FROM kv WHERE k LIKE ?", (f"{self._prefix}:%",))
        removed = 0
        for (key,) in rows:
            parts = str(key)[len(self._prefix) + 1 :].split(":")
            stamp = parts[1] if len(parts) > 1 else ""
            try:
                old = (
                    stamp < cutoff_month
                    if parts[0] == "usd_month"
                    else date.fromisoformat(stamp) < cutoff
                )
            except ValueError:
                continue
            if old:
                removed += self._db.execute_sync("DELETE FROM kv WHERE k = ?", (key,))
        return removed
