"""Every sentence the engine shows beside a move, in one place [O-80, O-84].

Pure functions, foundation layer, so the SEC adapter, the composer, the digest, the terminal
feed and the API all say the same thing the same way. Nothing here decides anything: which
story, which grade and whether to alert belong to ``scoring``. The UI shows these strings as
they come and never builds its own.

House rules: plain words, never "because", and no headline without a grade in front of it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo

from newsengine.models import Cause, Direction
from newsengine.taxonomy import EIGHT_K_LABELS

NO_CAUSE_YET: Final = "No clear cause yet."
NO_CAUSE_FOUND: Final = "No clear cause found."
STILL_LOOKING: Final = timedelta(minutes=60)  # "yet" becomes "found" after this long
NO_LIVE_PRICE: Final = "no live price"
_POSSIBLE: Final = re.compile(r"^Possible cause \(\d+ outlets?\): ")
_EXHIBITS: Final = "9.01"  # attached to almost every 8-K and says nothing by itself


# ------------------------------------------------------------------ the cause
def no_cause_text(age: timedelta = timedelta(0)) -> str:
    """``age``: time since the move was alerted."""
    return NO_CAUSE_FOUND if age >= STILL_LOOKING else NO_CAUSE_YET


def cause_text(
    cause: Cause | None,
    headline: str | None = None,
    *,
    outlets: int = 1,
    age: timedelta = timedelta(0),
) -> str:
    """The reason line of an alert.

    ``cause=None`` (a row from before O-80) reads like ``NONE``. With ``NONE``, ``headline``
    is a story that stays attached but is not the cause (a product launch, say): it is shown
    as "Latest headline". Pass no headline for opinion, price explainers and Form 4, which
    are never quoted beside a move."""
    text = " ".join((headline or "").split())
    if text and cause is Cause.LIKELY:
        return f"Likely cause: {text}"
    if text and cause is Cause.POSSIBLE:
        n = max(1, outlets)
        return f"Possible cause ({n} outlet{'' if n == 1 else 's'}): {text}"
    start = no_cause_text(age)
    return f"{start} Latest headline: {text}" if text else start


def confirmed_text(reason: str) -> str:
    """``Possible cause (1 outlet): X`` once X is confirmed: ``Likely cause: X`` [O-97]."""
    return _POSSIBLE.sub(lambda _: "Likely cause: ", reason, count=1)


# ------------------------------------------------------------------ the move
def pct(value: float) -> str:
    """``-2.1%``, ``+1.2%``, and ``0.0%`` without a sign for anything that rounds to it."""
    text = f"{value:+.1f}%"
    return "0.0%" if text in ("+0.0%", "-0.0%") else text


def leads_with_news(
    move_day: float | None, move_since_news: float | None, *, early_move: bool
) -> bool:
    """Show the move since the news first: always for an early move, otherwise only when the
    day's move points the other way."""
    if move_since_news is None:
        return False
    return early_move or (move_day is not None and move_day * move_since_news < 0)


def move_text(
    move_day: float | None, move_since_news: float | None = None, *, early_move: bool = False
) -> str:
    """``-2.1% since the news (+1.2% today)``, or ``-4.5% today``.

    ``move_day`` is the move against the previous regular close. After the bell that is
    ``Alert.move_prev_close_pct``, not ``move_pct``, or "today" is wrong [O-76]."""
    if move_since_news is not None and leads_with_news(
        move_day, move_since_news, early_move=early_move
    ):
        lead = f"{pct(move_since_news)} since the news"
        return lead if move_day is None else f"{lead} ({pct(move_day)} today)"
    return "n/a" if move_day is None else f"{pct(move_day)} today"


def shown_direction(
    move_day: float | None, move_since_news: float | None = None, *, early_move: bool = False
) -> Direction | None:
    """Arrow and colour for ``move_text``: the sign of the number it leads with.

    Presentation only. ``Alert.direction`` is part of the ladder's dedupe key and must not
    be overwritten with this."""
    lead = (
        move_since_news
        if leads_with_news(move_day, move_since_news, early_move=early_move)
        else move_day
    )
    if lead is None or pct(lead) == "0.0%":
        return None
    return Direction.UP if lead > 0 else Direction.DOWN


# ------------------------------------------------------------------ a dead price
def stale_price_text(
    price: float | None, at: datetime | None, tz: ZoneInfo, *, now: datetime | None = None
) -> str:
    """``no live price, last 178.56 at 21:00``, in the reader's zone (``quiet_hours.tz``).

    Shown instead of a percentage while ``Alert.price_stale`` is set. With ``now``, a price
    24 h old or more also carries its day: ``last 178.56 on Fri 18 Dec at 21:00``."""
    if price is None or at is None:
        return NO_LIVE_PRICE
    local = at.astimezone(tz)
    day = ""
    if now is not None and now - at >= timedelta(hours=24):
        day = f"on {local:%a} {local.day} {local:%b} "
    return f"{NO_LIVE_PRICE}, last {price:.2f} {day}at {local:%H:%M}"


# ------------------------------------------------------------------ price alerts on hold
CLOSE_NOT_CONFIRMED: Final = "previous close not confirmed yet"  # O-50
NO_PRICE_YET: Final = "no price yet"
STEP_HELD: Final = "the move seen at start-up may already have been sent"  # O-77


def on_hold_text(whys: Sequence[str], *, news_waits: bool = False) -> str | None:
    """``Price alerts on hold: previous close not confirmed yet. News alerts still work.``
    ``news_waits``: a stock has had no price at all, and its news alerts need one too."""
    if not whys:
        return None
    news = "News alerts also need a first price." if news_waits else "News alerts still work."
    return f"Price alerts on hold: {'; '.join(dict.fromkeys(whys))}. {news}"


# ------------------------------------------------------------------ the whole market
def market_wide_text(moved: int, watched: int, direction: Direction) -> str:
    """``3 of your 5 fell together``. Names no cause."""
    verb = "rose" if direction is Direction.UP else "fell"
    return f"{moved} of your {watched} {verb} together"


# ------------------------------------------------------------------ SEC filings
def eight_k_text(items: Sequence[str]) -> str:
    """Item codes in plain words: ``["2.02", "9.01"]`` gives ``financial results``."""
    codes = list(dict.fromkeys(c.strip() for c in items if c.strip()))
    codes = [c for c in codes if c != _EXHIBITS] or codes
    labels = [EIGHT_K_LABELS[c] for c in codes if c in EIGHT_K_LABELS]
    return "; ".join(dict.fromkeys(labels)) or "company update"


def eight_k_headline(company: str, items: Sequence[str], *, amendment: bool = False) -> str:
    """``NVIDIA CORP files 8-K: financial results``. The classifier reads this text, so a new
    label must keep ``test_wording``'s classifier check green."""
    form = "8-K/A amendment" if amendment else "8-K"
    return f"{company} files {form}: {eight_k_text(items)}"
