"""Spend guard for Claude calls (ARCH 11) [O-03, O-28, D-13].

Four caps, all persisted in the local SQLite ``kv`` table so a restart keeps the counts:

| Cap | Default | Refusal reason |
|---|---|---|
| calls per UTC day | 30 | ``calls_per_day`` |
| dollars per UTC day | $0.50 | ``usd_per_day`` |
| dollars per UTC month | $8.00 | ``usd_per_month`` |
| calls per story per UTC day | 3 | ``per_story_per_day`` |

Days and months are UTC, matching Anthropic's own spend-cap reset (00:00 UTC on the 1st).
Dollars come from the response ``usage`` times the price table in config.
"""

from __future__ import annotations

from typing import Literal

from newsengine.clock import Clock
from newsengine.config import SummariserSettings
from newsengine.localdb import LocalDB
from newsengine.summarise.base import Usage

BudgetReason = Literal["calls_per_day", "usd_per_day", "usd_per_month", "per_story_per_day"]
_PREFIX = "summariser:budget"


def cost_usd(input_tokens: int, output_tokens: int, prices_per_mtok: dict[str, float]) -> float:
    return (
        input_tokens * prices_per_mtok.get("input", 0.0)
        + output_tokens * prices_per_mtok.get("output", 0.0)
    ) / 1_000_000


class BudgetGuard:
    def __init__(self, localdb: LocalDB, clock: Clock, cfg: SummariserSettings) -> None:
        self._db = localdb
        self._clock = clock
        self.cfg = cfg

    # ------------------------------------------------------------ keys
    def _day(self) -> str:
        return self._clock.now().strftime("%Y-%m-%d")

    def _month(self) -> str:
        return self._clock.now().strftime("%Y-%m")

    def _get(self, key: str) -> float:
        v = self._db.kv_get(f"{_PREFIX}:{key}")
        return float(v) if v is not None else 0.0

    def _add(self, key: str, amount: float) -> None:
        self._db.kv_set(f"{_PREFIX}:{key}", repr(self._get(key) + amount))

    # ------------------------------------------------------------ reads
    def calls_today(self) -> int:
        return int(self._get(f"calls:{self._day()}"))

    def usd_today(self) -> float:
        return self._get(f"usd:{self._day()}")

    def usd_month(self) -> float:
        return self._get(f"usd_month:{self._month()}")

    def story_calls_today(self, story_id: str) -> int:
        return int(self._get(f"story:{self._day()}:{story_id}"))

    # ------------------------------------------------------------ guard
    def allow(self, story_id: str | None = None) -> Literal[True] | BudgetReason:
        """``True`` if one more call fits every cap, else the name of the first cap hit."""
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

    def cost_of(self, usage: Usage | None) -> float:
        """Dollars for ``usage``: from tokens x price table, or the usage's own figure when it
        carries no tokens (fakes)."""
        if usage is None:
            return 0.0
        if usage.input_tokens or usage.output_tokens:
            return cost_usd(usage.input_tokens, usage.output_tokens, self.cfg.prices_per_mtok)
        return usage.cost_usd

    def record(self, usage: Usage | None = None, *, story_id: str | None = None) -> float:
        """Count one API call (failed calls count too) and its cost. Returns the dollars added."""
        spent = self.cost_of(usage)
        self._add(f"calls:{self._day()}", 1)
        self._add(f"usd:{self._day()}", spent)
        self._add(f"usd_month:{self._month()}", spent)
        if story_id is not None:
            self._add(f"story:{self._day()}:{story_id}", 1)
        return spent
