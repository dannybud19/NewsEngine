"""Replay metrics and the labels reader (P9a) [D-14]."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from newsengine.models import Alert, AlertKind, Direction, ReferenceType, Session, Tier
from newsengine.replay.labels import Label, LabelError, load_labels, match, parse_yaml_list
from newsengine.replay.metrics import compute, render_markdown

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
DAY = date(2026, 12, 16)


def alert(n: int, ticker: str, minutes: float, **kw: Any) -> Alert:
    at = T0 + timedelta(minutes=minutes)
    base: dict[str, Any] = dict(
        id=f"al{n}",
        tier=Tier.INTERRUPT,
        kind=AlertKind.NEWS_AND_MOVE,
        tickers=[ticker],
        story_id=f"s{n}",
        session_day=DAY,
        ref_price=100.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        session=Session.REGULAR,
        reason=f"reason {n}",
        created_at=at,
        updated_at=at,
    )
    base.update(kw)
    return Alert(**base)


def label(symbol: str, start_min: float, end_min: float, must: bool = True) -> Label:
    return Label(
        symbol=symbol,
        start=T0 + timedelta(minutes=start_min),
        end=T0 + timedelta(minutes=end_min),
        must_alert=must,
    )


def test_match_window_is_start_minus_15_to_end_plus_60() -> None:
    lb = label("NVDA", 0, 30)
    assert match(alert(1, "NVDA", -15), lb)
    assert not match(alert(2, "NVDA", -15.1), lb)
    assert match(alert(3, "NVDA", 90), lb)
    assert not match(alert(4, "NVDA", 90.1), lb)
    assert not match(alert(5, "AAPL", 5), lb)


def test_market_wide_alert_matches_each_member() -> None:
    mw = alert(
        1,
        "AAPL",
        5,
        kind=AlertKind.MARKET_WIDE,
        tickers=["AAPL", "GOOGL", "MSFT"],
        members=["AAPL", "GOOGL", "MSFT"],
        direction=Direction.DOWN,
        window_start=T0,
    )
    assert match(mw, label("MSFT", 0, 10))


def test_recall_precision_lead_time() -> None:
    labels = [
        label("NVDA", 0, 30),  # hit at +4 min, then a duplicate at +20
        label("AMZN", 60, 90),  # hit at +62 min (lead 2 min)
        label("MSFT", 120, 150),  # missed
        label("AAPL", 200, 210, must=False),  # explicit negative: alerting is noise
    ]
    alerts = [
        alert(1, "NVDA", 4),
        alert(2, "NVDA", 20),  # duplicate on the NVDA label
        alert(3, "AMZN", 62, tier=Tier.DIGEST_PRIORITY, deferred=True),
        alert(4, "AAPL", 205),  # false positive (negative label)
        alert(5, "GOOGL", 300),  # false positive (no label)
        alert(6, "MSFT", 130, tier=Tier.DIGEST),  # digest filler: not an alert
    ]
    m = compute(alerts, labels, days=2, claude_calls=7)
    assert m.alerts == 5 and m.interrupts == 4 and m.deferred == 1
    assert m.recall == pytest.approx(2 / 3, abs=1e-4)
    # duplicates excluded from precision: 2 hits / (5 alerts - 1 duplicate)
    assert m.precision == pytest.approx(0.5)
    assert m.duplicates == 1 and m.duplicate_rate == pytest.approx(0.2)
    assert m.lead_time_median == pytest.approx(3.0)  # median of 4 and 2 minutes
    assert m.alerts_per_day == pytest.approx(2.5) and m.interrupts_per_day == pytest.approx(2.0)
    assert m.claude_calls == 7 and m.claude_calls_per_day == pytest.approx(3.5)
    assert [o.outcome for o in m.outcomes] == [
        "hit",
        "duplicate",
        "hit",
        "false_positive",
        "false_positive",
    ]
    assert [o.id for o in m.false_positives] == ["al4", "al5"]
    assert m.false_positives[0].labels and m.false_positives[1].labels == []
    assert len(m.missed) == 1 and m.missed[0].startswith("MSFT@")
    md = render_markdown(m)
    assert "must-alert recall | 0.67 (2/3)" in md and "Missed must-alert labels" in md


def _market_wide(n: int, minutes: float, members: list[str]) -> Alert:
    return alert(
        n,
        members[0],
        minutes,
        kind=AlertKind.MARKET_WIDE,
        tickers=members,
        members=members,
        direction=Direction.DOWN,
        window_start=T0,
        story_id=None,
        ladder_level=4,
    )


def test_one_alert_credits_every_label_it_matches() -> None:
    """A market-wide alert naming AAPL and MSFT satisfies both per-symbol labels."""
    labels = [label("AAPL", 0, 10), label("MSFT", 0, 10)]
    m = compute([_market_wide(1, 3, ["AAPL", "MSFT"])], labels)
    assert m.recall == 1.0 and m.must_hit == 2 and m.missed == []
    assert m.precision == 1.0 and m.duplicates == 0
    assert m.outcomes[0].labels == [lb.key for lb in labels]


def test_credit_is_order_independent_and_precision_never_above_one() -> None:
    """At 3% an AAPL price-only alert lands first; the market-wide alert in the same poll
    must still credit MSFT (it is a hit, not a duplicate)."""
    labels = [label("AAPL", 0, 10), label("MSFT", 0, 10)]
    alerts = [alert(1, "AAPL", 3), _market_wide(2, 3, ["AAPL", "MSFT"])]
    for order in (alerts, alerts[::-1]):
        m = compute(order, labels)
        assert m.recall == 1.0 and m.must_hit == 2
        assert m.precision is not None and m.precision <= 1.0
    # both alerts were first to a label (sorted by time, then id): two hits, no duplicate
    assert m.precision == 1.0 and m.duplicates == 0
    # a third alert on AAPL only is a duplicate, excluded from precision
    m = compute([*alerts, alert(3, "AAPL", 8)], labels)
    assert m.duplicates == 1 and m.precision == 1.0


def test_no_labels_gives_na_not_zero() -> None:
    m = compute([alert(1, "NVDA", 3)], None)
    assert m.labelled is False
    assert m.recall is None and m.precision is None and m.duplicate_rate is None
    assert m.alerts == 1 and [o.outcome for o in m.outcomes] == ["unlabelled"]
    md = render_markdown(m)
    assert "| precision | n/a |" in md and "n/a (no labels)" in md


def test_label_before_first_recording_is_reported_not_dropped() -> None:
    window = (T0, T0 + timedelta(hours=8))
    early = label("NVDA", -10, 5)  # starts 10 min before the first recording
    m = compute([alert(1, "NVDA", 2)], [early], windows=[window])
    assert m.must_labels == 0 and m.recall is None  # not scored ...
    assert len(m.outside_window) == 1 and m.outside_window[0].startswith("NVDA@")  # ... listed
    assert m.false_positives == []  # and its alert is not counted as noise
    assert "outside the replay window" in render_markdown(m)


def test_labels_outside_the_replayed_window_are_ignored() -> None:
    labels = [label("NVDA", 0, 30), label("NVDA", 60 * 24, 60 * 24 + 30)]  # next day
    m = compute(
        [alert(1, "NVDA", 3)], labels, windows=[(T0 - timedelta(hours=1), T0 + timedelta(hours=8))]
    )
    assert m.must_labels == 1 and m.recall == 1.0


def test_no_alerts_no_labels_gives_none_not_zero_division() -> None:
    m = compute([], [])
    assert m.recall is None and m.precision is None and m.lead_time_median is None
    assert m.alerts_per_day == 0.0


def test_load_labels_yaml_json_toml(tmp_path: Path) -> None:
    yaml_text = """
# a comment
- date: 2026-12-16
  symbol: nvda
  start: "2026-12-16T14:45:00Z"
  end: "2026-12-16T15:00:00Z"
  what: "revenue miss: shares fall"   # trailing comment
  must_alert: true
- symbol: AAPL
  start: 2026-12-16T15:15:00+00:00
  must_alert: false
"""
    (tmp_path / "l.yaml").write_text(yaml_text)
    labels = load_labels(tmp_path / "l.yaml")
    assert [lb.symbol for lb in labels] == ["NVDA", "AAPL"]
    assert labels[0].what == "revenue miss: shares fall" and labels[0].date == DAY
    assert labels[1].must_alert is False and labels[1].end == labels[1].start
    (tmp_path / "l.json").write_text(
        '[{"symbol": "MSFT", "start": "2026-12-16T21:30:00Z", "end": "2026-12-16T22:00:00Z"}]'
    )
    assert load_labels(tmp_path / "l.json")[0].must_alert is True
    (tmp_path / "l.toml").write_text(
        '[[labels]]\nsymbol = "AMZN"\nstart = "2026-12-16T16:00:00Z"\nmust_alert = false\n'
    )
    assert load_labels(tmp_path / "l.toml")[0].symbol == "AMZN"


@pytest.mark.parametrize(
    ("text", "msg"),
    [
        ("symbol: NVDA\n", "list item"),
        ("- symbol NVDA\n", "key: value"),
        ('- symbol: NVDA\n  start: "2026-12-16T14:45:00\n', "unclosed"),
    ],
)
def test_bad_yaml_names_the_line(text: str, msg: str) -> None:
    with pytest.raises(LabelError, match=msg):
        parse_yaml_list(text)


def test_label_needs_timezone_and_order(tmp_path: Path) -> None:
    p = tmp_path / "l.yaml"
    p.write_text('- symbol: NVDA\n  start: "2026-12-16T14:45:00"\n')
    with pytest.raises(LabelError, match="timezone"):
        load_labels(p)
    p.write_text('- symbol: NVDA\n  start: "2026-12-16T15:00:00Z"\n  end: "2026-12-16T14:00:00Z"\n')
    with pytest.raises(LabelError, match="before it starts"):
        load_labels(p)
    p.write_text("- what: nothing\n")
    with pytest.raises(LabelError, match="missing"):
        load_labels(p)


def test_fixture_day_labels_load() -> None:
    from tests.conftest import REPO_ROOT

    labels = load_labels(REPO_ROOT / "tests" / "fixtures" / "labels" / "fixture-day.yaml")
    assert sum(lb.must_alert for lb in labels) == 4 and len(labels) == 6


@pytest.mark.parametrize(
    ("body", "msg"),
    [
        ("  must_alert: ture\n", r"line 2: must_alert must be true or false, got 'ture'"),
        ('  must_alert: "true"\n', r"line 2: must_alert must be true or false"),
        ("  mustalert: true\n", r"line 2: unknown key 'mustalert'"),
        ("  date: 2026-13-45\n", r"line 2: date: not an ISO date"),
        ('  end: "nope"\n', r"line 2: end: not an ISO time"),
    ],
)
def test_strict_labels_name_field_and_line(tmp_path: Path, body: str, msg: str) -> None:
    p = tmp_path / "labels.yaml"
    p.write_text("- symbol: NVDA\n" + body + '  start: "2026-12-16T15:00:00Z"\n')
    with pytest.raises(LabelError, match=msg) as err:
        load_labels(p)
    assert str(p) in str(err.value)


def test_strict_labels_json_names_the_label(tmp_path: Path) -> None:
    p = tmp_path / "l.json"
    p.write_text('[{"symbol": "NVDA", "start": "2026-12-16T15:00:00Z", "must_alert": "yes"}]')
    with pytest.raises(LabelError, match=r"label #1: must_alert must be true or false"):
        load_labels(p)
    p.write_text("[not json")
    with pytest.raises(LabelError, match=r"l\.json"):
        load_labels(p)
