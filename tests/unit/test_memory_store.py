"""InMemoryStore internals not covered by the backend-neutral contract suite."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from newsengine.models import (
    Alert,
    AlertKind,
    ReferenceType,
    Session,
    Tier,
)
from newsengine.store import base
from newsengine.store.memory import InMemoryStore

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


async def test_compact_revalidates_and_is_all_or_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even if a paired field slipped out of FOREVER_FIELDS, compaction re-validates the
    result and writes nothing when it would be invalid (O-35 pairs price with time)."""
    loose = base.FOREVER_FIELDS["alerts"] - {"news_ref_time"}
    monkeypatch.setitem(base.FOREVER_FIELDS, "alerts", loose)
    store = InMemoryStore()
    a = Alert(
        id="a1",
        tier=Tier.INTERRUPT,
        kind=AlertKind.EARLY_MOVE,
        tickers=["NVDA"],
        story_id="s1",
        session_day=date(2026, 12, 17),
        ref_price=100.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        news_ref_price=101.0,
        news_ref_time=NOW - timedelta(days=41),
        session=Session.REGULAR,
        reason="r",
        created_at=NOW - timedelta(days=40),
        updated_at=NOW - timedelta(days=40),
    )
    await store.add_alert(a)
    with pytest.raises(ValidationError, match="O-35"):
        await store.compact("alerts", 0, 1, NOW, ["news_ref_time"])
    [kept] = await store.alerts()
    assert kept.news_ref_time is not None and kept.tier_retention == 0
