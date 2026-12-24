"""The exact sentences Danny reads [O-80, O-84]. Change one here only on purpose."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from newsengine.classify.rules import classify
from newsengine.models import Article, Cause, Direction, url_key_for
from newsengine.taxonomy import (
    CRITICAL_TYPES,
    EIGHT_K_ITEM_MAP,
    EIGHT_K_LABELS,
    EventType,
    SourceKind,
    event_type_for_8k_item,
)
from newsengine.wording import (
    CLOSE_NOT_CONFIRMED,
    NO_LIVE_PRICE,
    NO_PRICE_YET,
    cause_text,
    confirmed_text,
    eight_k_headline,
    eight_k_text,
    market_wide_text,
    move_text,
    on_hold_text,
    pct,
    shown_direction,
    stale_price_text,
)

LONDON = ZoneInfo("Europe/London")
HEAD = "US bans Nvidia H30 chip sales to China"
MIN = timedelta(minutes=1)


# ------------------------------------------------------------------ cause
@pytest.mark.parametrize(
    ("cause", "headline", "kw", "expected"),
    [
        (Cause.LIKELY, HEAD, {}, f"Likely cause: {HEAD}"),
        (Cause.LIKELY, HEAD, {"outlets": 4}, f"Likely cause: {HEAD}"),
        (Cause.POSSIBLE, HEAD, {}, f"Possible cause (1 outlet): {HEAD}"),
        (Cause.POSSIBLE, HEAD, {"outlets": 3}, f"Possible cause (3 outlets): {HEAD}"),
        (Cause.POSSIBLE, HEAD, {"outlets": 0}, f"Possible cause (1 outlet): {HEAD}"),
        (Cause.NONE, None, {}, "No clear cause yet."),
        (Cause.NONE, None, {"age": 59 * MIN}, "No clear cause yet."),
        (Cause.NONE, None, {"age": 60 * MIN}, "No clear cause found."),
        (Cause.NONE, HEAD, {}, f"No clear cause yet. Latest headline: {HEAD}"),
        (Cause.NONE, HEAD, {"age": 90 * MIN}, f"No clear cause found. Latest headline: {HEAD}"),
        (None, None, {}, "No clear cause yet."),  # a row from before O-80
        (Cause.LIKELY, None, {}, "No clear cause yet."),  # never an empty "Likely cause: "
        (Cause.LIKELY, "  Two\n lines ", {}, "Likely cause: Two lines"),
    ],
)
def test_cause_text(cause: Cause | None, headline: str | None, kw: dict, expected: str) -> None:
    assert cause_text(cause, headline, **kw) == expected


# ------------------------------------------------------------------ move
@pytest.mark.parametrize(
    ("day", "news", "early", "text", "direction"),
    [
        (1.2, -2.1, True, "-2.1% since the news (+1.2% today)", Direction.DOWN),
        (-2.2, -2.5, True, "-2.5% since the news (-2.2% today)", Direction.DOWN),
        (None, 1.6, True, "+1.6% since the news", Direction.UP),
        # not an early move: the news number leads only when the signs differ
        (4.1, -1.0, False, "-1.0% since the news (+4.1% today)", Direction.DOWN),
        (-4.5, -3.0, False, "-4.5% today", Direction.DOWN),
        (4.5, None, False, "+4.5% today", Direction.UP),
        (-0.04, None, False, "0.0% today", None),
        (None, None, False, "n/a", None),
    ],
)
def test_move_text_and_direction(
    day: float | None, news: float | None, early: bool, text: str, direction: Direction | None
) -> None:
    assert move_text(day, news, early_move=early) == text
    assert shown_direction(day, news, early_move=early) is direction


def test_pct_has_no_signed_zero() -> None:
    assert [pct(v) for v in (0.0, -0.01, 0.04, -0.06)] == ["0.0%", "0.0%", "0.0%", "-0.1%"]


# ------------------------------------------------------------------ dead price
def test_stale_price_text() -> None:
    close = datetime(2026, 12, 18, 21, 0, tzinfo=UTC)  # a Friday, 16:00 New York
    plain = "no live price, last 178.56 at 21:00"
    assert stale_price_text(178.56, close, LONDON) == plain
    assert stale_price_text(178.56, close, LONDON, now=close + timedelta(hours=13)) == plain
    assert (
        stale_price_text(178.56, close, LONDON, now=close + timedelta(hours=61))
        == "no live price, last 178.56 on Fri 18 Dec at 21:00"
    )
    summer = datetime(2026, 7, 1, 20, 0, tzinfo=UTC)
    assert stale_price_text(180, summer, LONDON) == "no live price, last 180.00 at 21:00"
    assert stale_price_text(None, None, LONDON) == "no live price"
    assert "%" not in plain


# ------------------------------------------------------------------ market-wide
def test_market_wide_text() -> None:
    assert market_wide_text(3, 5, Direction.DOWN) == "3 of your 5 fell together"
    assert market_wide_text(5, 5, Direction.UP) == "5 of your 5 rose together"


# ------------------------------------------------------------------ 8-K
def test_eight_k_text() -> None:
    assert eight_k_text(["2.02", "9.01"]) == "financial results"
    assert eight_k_text(["9.01"]) == "financial statements and exhibits"
    assert eight_k_text([" 5.02 ", "5.02", "8.01"]) == (
        "change to directors, senior officers or their pay; other company news"
    )
    assert eight_k_text([]) == eight_k_text(["6.99"]) == "company update"
    assert eight_k_headline("NVIDIA CORP", ["2.02"]) == "NVIDIA CORP files 8-K: financial results"
    assert eight_k_headline("NVIDIA CORP", ["2.02"], amendment=True) == (
        "NVIDIA CORP files 8-K/A amendment: financial results"
    )


def test_every_mapped_item_has_a_label() -> None:
    assert set(EIGHT_K_ITEM_MAP) <= set(EIGHT_K_LABELS)


@pytest.mark.parametrize("company", ["NVIDIA CORP", "Apple Inc.", "AMAZON COM INC"])
@pytest.mark.parametrize("code", [*EIGHT_K_LABELS, "6.99"])
def test_label_never_changes_the_event_type(code: str, company: str) -> None:
    """The classifier reads the headline. The type must come from the item code alone: a
    label that reads as an exit would push every director appointment as a CEO exit."""
    base = event_type_for_8k_item(code)
    title = eight_k_headline(company, [code])
    url = f"https://www.sec.gov/{code}"
    t = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)
    filing = Article(
        id=url_key_for(url),
        canonical_url=url,
        outlet_id="sec",
        source_kind=SourceKind.FILING,
        title=title,
        title_norm=title.lower(),
        one_line=title,
        published_at=t,
        seen_at=t,
        event_type=base,
    )
    assert classify(filing).event_type is base
    assert base not in CRITICAL_TYPES and base is not EventType.EXEC_EXIT


# ------------------------------------------------------------------ house style
def test_plain_words_only() -> None:
    said = [
        *EIGHT_K_LABELS.values(),
        *(cause_text(c, HEAD) for c in Cause),
        move_text(1.2, -2.1, early_move=True),
        market_wide_text(3, 5, Direction.DOWN),
    ]
    for text in said:
        assert "\u2014" not in text and "because" not in text.lower(), text


def test_on_hold_text() -> None:
    assert on_hold_text([]) is None
    assert on_hold_text([CLOSE_NOT_CONFIRMED] * 5) == (
        "Price alerts on hold: previous close not confirmed yet. News alerts still work."
    )
    assert on_hold_text([NO_LIVE_PRICE, NO_PRICE_YET], news_waits=True) == (
        "Price alerts on hold: no live price; no price yet. News alerts also need a first price."
    )


def test_confirmed_text() -> None:
    for n in (1, 3):
        assert (
            confirmed_text(cause_text(Cause.POSSIBLE, HEAD, outlets=n)) == f"Likely cause: {HEAD}"
        )
    assert confirmed_text(HEAD) == HEAD
