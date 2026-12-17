"""Replay metrics against labels (ARCH 17, research 09 s7.5) [D-14].

Which rows count as alerts: the ones that reached Danny, i.e. ``INTERRUPT`` pushes and
``DIGEST_PRIORITY`` items (quiet hours move an interrupt there, O-47). Plain ``DIGEST`` and
``AMBIENT`` rows are digest filler, not alerts.

| metric | definition |
|---|---|
| recall | ``must_alert`` labels hit by an alert / ``must_alert`` labels |
| precision | first hits on ``must_alert`` labels / (alerts - duplicates) |
| duplicates | alerts on a label an earlier alert already hit (excluded from precision) |
| duplicate_rate | duplicates / alerts |
| false positives | alerts matching no ``must_alert`` label (an explicit negative or nothing) |
| lead time | median minutes from label start to its first alert |
| alerts / interrupts per day | counts divided by days replayed |
| deferred | alerts moved to the digest by quiet hours |
| claude_calls | summaries the replay would have asked Claude for (one per story version) |
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from newsengine.models import Alert, Tier
from newsengine.replay.labels import Label, alert_time, match

COUNTED_TIERS = (Tier.INTERRUPT, Tier.DIGEST_PRIORITY)


@dataclass(frozen=True)
class AlertOutcome:
    id: str
    at: str
    tier: str
    kind: str
    tickers: list[str]
    outcome: str  # "hit" | "duplicate" | "false_positive"
    label: str | None
    reason: str


@dataclass(frozen=True)
class Metrics:
    days: int
    alerts: int
    interrupts: int
    deferred: int
    alerts_per_day: float
    interrupts_per_day: float
    recall: float | None
    precision: float | None
    lead_time_median: float | None  # minutes
    duplicates: int
    duplicate_rate: float | None
    claude_calls: int
    claude_calls_per_day: float
    must_labels: int
    must_hit: int
    missed: list[str] = field(default_factory=list)
    false_positives: list[AlertOutcome] = field(default_factory=list)
    outcomes: list[AlertOutcome] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def headline(self) -> dict[str, Any]:
        """The compare-table columns."""
        return {
            "alerts_per_day": self.alerts_per_day,
            "interrupts_per_day": self.interrupts_per_day,
            "recall": self.recall,
            "precision": self.precision,
            "lead_time_median": self.lead_time_median,
            "duplicate_rate": self.duplicate_rate,
            "deferred": self.deferred,
            "claude_calls": self.claude_calls,
        }


def counted(alerts: Iterable[Alert]) -> list[Alert]:
    """Alerts that reached Danny, in time order (ties by id, so the order is stable)."""
    rows = [a for a in alerts if a.tier in COUNTED_TIERS]
    return sorted(rows, key=lambda a: (alert_time(a), a.id))


def labels_in(labels: Iterable[Label], windows: Sequence[tuple[datetime, datetime]]) -> list[Label]:
    """Labels whose start falls inside a replayed window (labels for other days are ignored)."""
    return [lb for lb in labels if any(lo <= lb.start <= hi for lo, hi in windows)]


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def compute(
    alerts: Iterable[Alert],
    labels: Iterable[Label],
    *,
    days: int = 1,
    claude_calls: int = 0,
    windows: Sequence[tuple[datetime, datetime]] | None = None,
) -> Metrics:
    rows = counted(alerts)
    all_labels = list(labels)
    if windows is not None:
        all_labels = labels_in(all_labels, windows)
    must = [lb for lb in all_labels if lb.must_alert]
    first_hit: dict[str, datetime] = {}
    outcomes: list[AlertOutcome] = []
    duplicates = 0
    for a in rows:
        label_key: str | None
        hits = [lb for lb in must if match(a, lb)]
        fresh = [lb for lb in hits if lb.key not in first_hit]
        if fresh:
            lb = fresh[0]
            first_hit[lb.key] = alert_time(a)
            outcome, label_key = "hit", lb.key
        elif hits:
            duplicates += 1
            outcome, label_key = "duplicate", hits[0].key
        else:
            negative = next((lb for lb in all_labels if not lb.must_alert and match(a, lb)), None)
            outcome, label_key = "false_positive", negative.key if negative else None
        outcomes.append(
            AlertOutcome(
                id=a.id,
                at=alert_time(a).isoformat(),
                tier=a.tier.value,
                kind=a.kind.value,
                tickers=list(a.tickers),
                outcome=outcome,
                label=label_key,
                reason=a.reason,
            )
        )
    leads = [
        (first_hit[lb.key] - lb.start).total_seconds() / 60 for lb in must if lb.key in first_hit
    ]
    days = max(1, days)
    interrupts = sum(1 for a in rows if a.tier is Tier.INTERRUPT)
    return Metrics(
        days=days,
        alerts=len(rows),
        interrupts=interrupts,
        deferred=sum(1 for a in rows if a.deferred),
        alerts_per_day=round(len(rows) / days, 4),
        interrupts_per_day=round(interrupts / days, 4),
        recall=_ratio(len(first_hit), len(must)),
        precision=_ratio(len(first_hit), len(rows) - duplicates),
        lead_time_median=round(statistics.median(leads), 2) if leads else None,
        duplicates=duplicates,
        duplicate_rate=_ratio(duplicates, len(rows)),
        claude_calls=claude_calls,
        claude_calls_per_day=round(claude_calls / days, 4),
        must_labels=len(must),
        must_hit=len(first_hit),
        missed=[f"{lb.key} {lb.what}".strip() for lb in must if lb.key not in first_hit],
        false_positives=[o for o in outcomes if o.outcome == "false_positive"],
        outcomes=outcomes,
    )


def fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def render_markdown(m: Metrics, title: str = "Replay report") -> str:
    lines = [
        f"# {title}",
        "",
        "| metric | value |",
        "|---|---|",
        f"| days | {m.days} |",
        f"| alerts (interrupt + digest priority) | {m.alerts} |",
        f"| interrupts | {m.interrupts} |",
        f"| alerts per day | {fmt(m.alerts_per_day)} |",
        f"| interrupts per day | {fmt(m.interrupts_per_day)} |",
        f"| deferred to digest | {m.deferred} |",
        f"| must-alert recall | {fmt(m.recall)} ({m.must_hit}/{m.must_labels}) |",
        f"| precision | {fmt(m.precision)} |",
        f"| lead time median (min) | {fmt(m.lead_time_median)} |",
        f"| duplicates | {m.duplicates} (rate {fmt(m.duplicate_rate)}) |",
        f"| Claude calls | {m.claude_calls} ({fmt(m.claude_calls_per_day)} per day) |",
        "",
    ]
    if m.outcomes:
        lines += ["## Alerts", "", "| time (UTC) | tier | kind | tickers | outcome | reason |"]
        lines.append("|---|---|---|---|---|---|")
        for o in m.outcomes:
            reason = o.reason.replace("|", "/")
            lines.append(
                f"| {o.at} | {o.tier} | {o.kind} | {','.join(o.tickers)} | {o.outcome} | {reason} |"
            )
        lines.append("")
    if m.missed:
        lines += ["## Missed must-alert labels", ""]
        lines += [f"- {x}" for x in m.missed]
        lines.append("")
    return "\n".join(lines)
