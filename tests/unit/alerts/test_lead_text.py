"""The number an alert leads with, the same in the log line, the digest and the feed [O-80]."""

from __future__ import annotations

from datetime import UTC
from typing import Any

import pytest

from newsengine.alerts.composer import AlertComposer
from newsengine.alerts.presentation import lead_text
from newsengine.feed.render import render
from newsengine.models import Alert, Direction
from tests.unit.feed.test_render import _alert

BOTH = "-2.1% since the news (+1.2% today)"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"kind": "early_move", "move_pct": 1.2, "move_since_news_pct": -2.1}, BOTH),
        ({"move_pct": 1.2, "move_since_news_pct": -2.1}, BOTH),
        ({"move_pct": -4.4, "move_since_news_pct": -2.1}, None),
        # the news came at the low: the step is still about the fall
        ({"move_pct": -4.5, "move_since_news_pct": 0.3, "ladder_level": 4}, None),
        ({"move_pct": 1.2, "price_stale": True}, "no live price"),
        (
            {
                "kind": "early_move",
                "reference_type": "session_close",
                "move_pct": -2.0,
                "move_prev_close_pct": 1.2,
                "move_since_news_pct": -2.1,
            },
            BOTH,
        ),
    ],
)
def test_lead(fields: dict[str, Any], expected: str | None) -> None:
    payload = _alert(direction="up", **fields)
    a = Alert.model_validate(payload)
    key = a.dedupe_key
    assert lead_text(a) == expected
    line = render("alert", payload, tz=UTC)
    assert line is not None
    shown = expected or f"{a.move_pct:+.1f}%"
    assert shown in line and shown in AlertComposer.message(a)
    if expected == BOTH:
        assert f"[red]{BOTH}" in line  # the colour follows the number it leads with
    # presentation only: the stored direction is part of the key of a price step
    assert a.direction is Direction.UP and a.dedupe_key == key
