"""Split and reverse-split sanity guard (ARCH 10.3 first gate) [O-32, research 08 row 3].

An unadjusted previous close against a post-split price looks like a crash (NVDA 10:1 in June
2024 reads as -90%). The guard:

- ``check`` returns ``hold`` when abs(move_day) >= ``split_guard_pct`` (40%) or price/ref sits
  near a split ratio (1/2, 1/3, 1/4, 1/5, 1/10, 1/20 or the inverse) and no story corroborates
  the move. It returns ``release`` once a second provider confirms both price and previous
  close, and ``pass`` when the move is not suspicious or a story is attached.
- ``corporate_actions`` from config adjust the reference: a 10:1 split on its effective date
  divides the reference close by 10, so the move is measured against a comparable price.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Literal, Protocol

from newsengine.config import CorporateAction, Settings

SplitVerdict = Literal["pass", "hold", "release"]

SPLIT_RATIOS: tuple[float, ...] = (2.0, 3.0, 4.0, 5.0, 10.0, 20.0)
RATIO_TOLERANCE = 0.03  # 3% around an exact ratio counts as "near"


def near_split_ratio(price: float, ref: float, tol: float = RATIO_TOLERANCE) -> bool:
    if price <= 0 or ref <= 0:
        return False
    r = price / ref
    for k in SPLIT_RATIOS:
        for target in (k, 1.0 / k):
            if abs(r - target) <= tol * target:
                return True
    return False


class PriceLike(Protocol):
    """What the guard reads: a ``PriceState`` or an ``AlertCandidate`` both fit."""

    @property
    def price(self) -> float | None: ...
    @property
    def ref_price(self) -> float | None: ...
    @property
    def move_day(self) -> float | None: ...


class SplitGuard:
    def __init__(
        self, cfg: Settings, corporate_actions: Iterable[CorporateAction] | None = None
    ) -> None:
        self.threshold = cfg.price.split_guard_pct
        actions = cfg.corporate_actions if corporate_actions is None else corporate_actions
        self._ratios: dict[tuple[str, date], float] = {}
        for a in actions:
            if a.ratio <= 0:
                raise ValueError(f"corporate action ratio must be positive: {a!r}")
            self._ratios[(a.ticker.upper(), date.fromisoformat(a.date))] = a.ratio

    def ratio(self, ticker: str, day: date) -> float:
        """Split ratio effective on ``day`` (1.0 when none). 10 means 10-for-1."""
        return self._ratios.get((ticker.upper(), day), 1.0)

    def adjusted_ref(self, ticker: str, day: date, ref_price: float) -> float:
        """The reference close made comparable with post-action prices: ref / ratio."""
        return ref_price / self.ratio(ticker, day)

    def suspicious(self, move_day: float | None, price: float | None, ref: float | None) -> bool:
        if move_day is not None and abs(move_day) >= self.threshold:
            return True
        return price is not None and ref is not None and near_split_ratio(price, ref)

    def check(
        self,
        ticker: str,
        price_state: PriceLike,
        has_story: bool,
        second_source_confirms: bool,
        *,
        move_day: float | None = None,
        ref_price: float | None = None,
    ) -> SplitVerdict:
        """``move_day``/``ref_price`` override the state's values (the Decider passes the
        corporate-action adjusted ones)."""
        ref = price_state.ref_price if ref_price is None else ref_price
        move = move_day
        if move is None:
            move = price_state.move_day
            if ref_price is not None and price_state.price is not None:
                move = (price_state.price - ref_price) / ref_price * 100
        if not self.suspicious(move, price_state.price, ref):
            return "pass"
        if has_story:
            return "pass"
        if second_source_confirms:
            return "release"
        return "hold"
