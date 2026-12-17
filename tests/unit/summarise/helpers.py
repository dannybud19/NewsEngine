"""Builders shared by the summariser tests (no network, no key)."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from newsengine.localdb import LocalDB
from newsengine.models import Session
from newsengine.summarise.base import SummaryArticle, SummaryRequest, story_version

T0 = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)


def article(
    i: int,
    title: str,
    snippet: str | None = None,
    *,
    outlets: int = 1,
    minutes_ago: int = 10,
    source: str = "reuters.com",
) -> SummaryArticle:
    return SummaryArticle(
        id=f"art{i}",
        source=source,
        published_at=T0 - timedelta(minutes=minutes_ago),
        title=title,
        snippet=snippet,
        url=f"https://example.com/{i}",
        outlets=outlets,
    )


def request(
    *articles: SummaryArticle,
    move_pct: float | None = -5.2,
    story_id: str = "story-1",
    session: Session = Session.REGULAR,
    as_of: datetime = T0,
) -> SummaryRequest:
    return SummaryRequest(
        ticker="NVDA",
        company="NVIDIA Corporation",
        move_pct=move_pct,
        from_price=136.10,
        to_price=129.02,
        window="today",
        session=session,
        as_of=as_of,
        story_id=story_id,
        story_version=story_version([a.id for a in articles]),
        articles=tuple(articles),
    )


@pytest.fixture(autouse=True)
def _close_localdbs(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Close every LocalDB a test opened, so no sqlite ResourceWarning leaks into the run."""
    opened: list[LocalDB] = []
    original = LocalDB.__init__

    def tracking_init(self: LocalDB, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(LocalDB, "__init__", tracking_init)
    yield
    for db in opened:
        with contextlib.suppress(Exception):
            db.close()
