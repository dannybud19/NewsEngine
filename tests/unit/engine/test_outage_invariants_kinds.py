"""Fix round 8 (PR #25 review of eb13db5): the rules of ``test_outage_invariants.py``
hold for every alert kind, not only for single ladder steps, and whenever Mongo returns.

(ix)  Every alert kind (ladder step, market-wide, news) is delivered once: a recovery, a
      second outage or a restart never repeats one that is still standing.
(x)   Once Mongo has answered, history is known: a move that starts afterwards alerts,
      even when no quote had succeeded before the recovery.
(xi)  A reset is a live quote dated strictly after the step: one dated at the alert, or
      before it, re-arms nothing.

Generated over: alert kind, when Mongo is reachable (always, never, back before the first
quote, back between crossing and push, back after the push, a second outage), whether
quotes work from the start, and how the engine restarts in between.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from newsengine.clock import FakeClock
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeNews
from tests.unit.engine.test_outage_invariants import Watch
from tests.unit.engine.test_outage_merge import DAYS, HOW_NAMES, restart, spread
from tests.unit.engine.test_outage_restart import MIN, Box
from tests.unit.engine.test_outage_round8 import ScriptedMarket, until_pushed

SEC = timedelta(seconds=1)
KINDS = ["step", "market_wide", "news"]
# Minute -> is Mongo down from then on. Minutes from 100 up count from the move (100 is
# the minute it starts), the others from the engine's start.
MONGO: dict[str, dict[float, bool]] = {
    "up": {},
    "down": {0: True},
    "back_before_quote": {0: True, 2: False},
    "back_mid": {0: True, 100.6: False},
    "back_late": {0: True, 114: False},
    "twice": {0: True, 105: False, 110: True, 116: False},
    "later_outage": {105: True, 116: False},
}
# late: no quote succeeds in the first three minutes. The reference price is then
# provisional for some minutes more, so the move starts at minute 10 instead of 4: a move
# already there on the first quote that can be judged is a O-77 hold, not this rule.
QUOTES = {"live": 4, "late": 10}
TITLES = (
    ("Reuters", "reuters.com", "Nvidia preliminary quarterly revenue misses estimates"),
    ("Bloomberg", "bloomberg.com", "Nvidia says quarterly revenue came in below estimates"),
    ("CNBC", "cnbc.com", "Nvidia preliminary earnings miss analyst estimates"),
)


def script(kind: str, clock: FakeClock, day: datetime, quotes: str) -> ScriptedMarket:
    market = ScriptedMarket(clock)
    move = day + QUOTES[quotes] * MIN
    if quotes == "late":
        market.back = day + 3 * MIN
    if kind == "step":
        market.set_move("NVDA", day, 0.0)
        market.set_move("NVDA", move, 7.5)
    elif kind == "market_wide":
        for sym in ("NVDA", "AAPL", "MSFT"):
            market.set_move(sym, day, 0.0)
            market.set_move(sym, move, 4.5)
    else:
        market.set_move("NVDA", day, 0.2)
        market.set_move("NVDA", move, -2.4)
        for src, host, title in TITLES:
            url = f"https://www.{host}/nv/"
            market.add_news(FakeNews("NVDA", move - MIN / 2, title, url, src, "Miss."))
    return market


CASES = spread(
    KINDS,
    list(MONGO),
    list(QUOTES),
    HOW_NAMES,
    DAYS[1:],
    fast=3,
    keep=[
        ("market_wide", "back_late", "live", "none", DAYS[1]),
        ("step", "back_before_quote", "late", "none", DAYS[2]),
    ],
)


@pytest.mark.parametrize(("kind", "mongo", "quotes", "how", "day"), CASES)
async def test_ix_x_each_kind_is_delivered_once(
    tmp_path: Path, kind: str, mongo: str, quotes: str, how: str, day: datetime
) -> None:
    clock = FakeClock(day)
    fake = FakeMongo()
    t0 = QUOTES[quotes]
    plan = {(m - 100 + t0 if m >= 100 else m): down for m, down in MONGO[mongo].items()}
    fake.down = plan.get(0, False)
    box = Box(tmp_path, fake, clock, script(kind, clock, day, quotes))
    watch = Watch(box, fake)
    await box.start()
    try:
        for minute in sorted({*plan, t0 + 8.0, t0 + 26.0} - {0}):
            await clock.run_until(day + minute * MIN)
            await watch.check()
            if minute in plan:
                fake.down = plan[minute]
            if minute == t0 + 8:
                await restart(box, how)
        pushes = await watch.check()
        if kind == "step":
            assert [p.payload["ladder_level"] for p in pushes] == [7]
        elif kind == "market_wide":
            assert [p.payload["kind"] for p in pushes] == ["market_wide"]
        else:
            assert len({p.payload["story_id"] for p in pushes}) == len(pushes) == 1
        if not fake.down:
            await watch.settled()
    finally:
        await box.stop()


# ------------------------------------------ (xi) a reset is dated strictly after the step
def boundary_market(kind: str, clock: FakeClock, at: datetime, pct: float | None) -> Any:
    """Every ticker of the alert moves to ``pct`` (None: to the move that alerts)."""
    market = ScriptedMarket(clock)
    tickers = ("NVDA",) if kind == "step" else ("NVDA", "AAPL", "MSFT")
    for sym in tickers:
        market.set_move(sym, at, pct if pct is not None else 7.5 if kind == "step" else 4.5)
    return market


@pytest.mark.parametrize(
    ("kind", "offset", "how", "day"),
    spread(
        ["step", "market_wide"],
        [0, -1, 2],
        ["none", "stop", "crash"],
        DAYS[1:],
        fast=1,
        keep=[("step", 2, "none", DAYS[1]), ("market_wide", 0, "stop", DAYS[2])],
    ),
)
async def test_xi_only_a_quote_dated_after_the_step_resets(
    tmp_path: Path, kind: str, offset: int, how: str, day: datetime
) -> None:
    """The move falls to 0% on quotes the provider dates ``offset`` seconds from the
    alert, then returns. Dated at the alert or before it: one alert. Dated after: two."""
    day = day + timedelta(microseconds=55904)  # the engine's time is not on a second
    clock = FakeClock(day)
    fake = FakeMongo()
    box = Box(tmp_path, fake, clock, boundary_market(kind, clock, day, None))
    watch = Watch(box, fake)
    await box.start()
    try:
        [push] = await until_pushed(box, watch, 1, day + 5 * MIN)
        made = datetime.fromisoformat(push.payload["created_at"])
        market = box.market
        for sym in list(market.paths):
            market.set_move(sym, clock.now(), 0.0)
        market.stamp = made.replace(microsecond=0) + offset * SEC
        if offset <= 0:
            assert market.stamp <= made
        await restart(box, how)
        # a market-wide group takes new members for ten minutes: return after that
        await clock.run_until(made + (90 * SEC if kind == "step" else 11 * MIN))
        market.stamp = None
        for sym in list(market.paths):
            market.set_move(sym, clock.now(), 7.5 if kind == "step" else 4.5)
        await clock.run_until(clock.now() + 6 * MIN)
        assert len(await watch.settled()) == (2 if offset > 0 else 1)
    finally:
        await box.stop()
