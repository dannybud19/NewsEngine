"""Headline fallback (research 07 section 7) and the fake summariser's modes."""

from __future__ import annotations

from datetime import timedelta

import pytest

from newsengine.clock import FakeClock
from newsengine.models import ReasonStatus
from newsengine.summarise.base import (
    NO_CATALYST_TEXT,
    NO_NEWS_TEXT,
    GuardFailure,
    SpendCapReached,
    SummariserAuthError,
    SummariserRefused,
    SummariserTransient,
)
from newsengine.summarise.fake import FakeSummariser
from newsengine.summarise.fallback import HeadlineFallbackSummariser
from tests.unit.summarise.helpers import article, request


async def test_picks_most_covered_headline() -> None:
    req = request(
        article(1, "Small blog says chips are fine", outlets=1, minutes_ago=1),
        article(2, "US widens chip export curbs", outlets=5, minutes_ago=30),
        article(3, "Older wide story", outlets=5, minutes_ago=60),
    )
    res = await HeadlineFallbackSummariser().summarise(req)
    assert res.reason == "US widens chip export curbs"
    assert res.cited_ids == ("art2",)
    assert res.status is ReasonStatus.UNSUMMARISED
    assert res.confidence.value == "low"


async def test_ties_on_outlets_go_to_most_recent() -> None:
    req = request(article(1, "Old", outlets=2, minutes_ago=50), article(2, "New", outlets=2))
    assert (await HeadlineFallbackSummariser().summarise(req)).reason == "New"


async def test_no_articles_says_no_news() -> None:
    res = await HeadlineFallbackSummariser().summarise(request())
    assert res.reason == NO_NEWS_TEXT
    assert res.status is ReasonStatus.UNSUMMARISED


async def test_long_headline_trimmed() -> None:
    title = " ".join(["word"] * 40)
    res = await HeadlineFallbackSummariser(max_words=25).summarise(request(article(1, title)))
    assert res.trimmed
    assert res.reason.endswith("...")
    assert len(res.reason.split()) == 25


async def test_fake_ok_and_no_catalyst() -> None:
    req = request(article(1, "Nvidia wins $2 billion order"))
    res = await FakeSummariser().summarise(req)
    assert res.status is ReasonStatus.SUMMARISED
    assert res.reason == "Nvidia wins $2 billion order"
    assert res.cited_ids == ("art1",)
    empty = await FakeSummariser().summarise(request())
    assert empty.reason == NO_CATALYST_TEXT
    assert empty.status is ReasonStatus.NO_CATALYST
    nc = await FakeSummariser("no_catalyst").summarise(req)
    assert nc.status is ReasonStatus.NO_CATALYST


@pytest.mark.parametrize(
    ("mode", "exc"),
    [
        ("overloaded", SummariserTransient),
        ("timeout", SummariserTransient),
        ("spend_cap", SpendCapReached),
        ("auth", SummariserAuthError),
        ("refusal", SummariserRefused),
        ("malformed", GuardFailure),
        ("hallucinated_number", GuardFailure),
        ("unknown_id", GuardFailure),
    ],
)
async def test_fake_failure_modes(mode: str, exc: type[Exception]) -> None:
    fake = FakeSummariser(mode)
    with pytest.raises(exc):
        await fake.summarise(request(article(1, "Nvidia wins $2 billion order")))
    assert fake.calls == 1


async def test_fake_delay_runs_on_the_clock(fake_clock: FakeClock) -> None:
    import asyncio

    fake = FakeSummariser(delay_s=12, clock=fake_clock)
    task = asyncio.ensure_future(fake.summarise(request(article(1, "x"))))
    await fake_clock.settle()
    assert not task.done()
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=11))
    assert not task.done()
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=1))
    assert task.done()


def test_fake_rejects_bad_config() -> None:
    with pytest.raises(ValueError):
        FakeSummariser("nope")
    with pytest.raises(ValueError):
        FakeSummariser(delay_s=1)
