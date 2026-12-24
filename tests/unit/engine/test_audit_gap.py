"""News published just before the lid closes is found after the wake (audit B2) [O-87]."""

from __future__ import annotations

from datetime import timedelta

import pytest

from newsengine.clock import FakeClock
from tests.fakes.market import FakeMarket, FakeNews, bus_events, et, make_engine

D = (2026, 12, 16)


@pytest.mark.parametrize("sleep_min", [10, 25, 60, 180])
@pytest.mark.parametrize("lag_s", [30, 90, 240])
async def test_news_published_just_before_lid_close(sleep_min: int, lag_s: int) -> None:
    """Published ``lag_s`` before the lid closes, first served by the provider during the sleep."""
    clock = FakeClock(et(*D, 9, 30))
    market = FakeMarket(clock)
    eng = make_engine(clock, market)
    await eng.start()
    await clock.run_until(et(*D, 10, 7))
    pub = clock.now() - timedelta(seconds=lag_s)
    clock.advance(sleep_min * 60, sleep_gap=True)
    market.add_news(
        FakeNews(
            id=77,
            published_at=pub,
            ticker="NVDA",
            headline="Nvidia to acquire Arm for $40 billion",
            source="Reuters",
            url="https://www.reuters.com/a-77",
        )
    )
    await clock.run_until(clock.now() + timedelta(hours=2))
    stories = await eng.store.stories(et(*D, 0, 0))
    assert len(stories) == 1
    assert await bus_events(eng, "alert") == []  # gap news is digest only [D-10]
    await eng.stop()
