"""Replay metrics against labels (ARCH 17, research 09 s7.5) [D-14].

Which rows count as alerts: the ones that reached Danny, i.e. ``INTERRUPT`` pushes and
``DIGEST_PRIORITY`` items (quiet hours move an interrupt there, O-47). Plain ``DIGEST`` and
``AMBIENT`` rows are digest filler, not alerts.

| metric | definition |
|---|---|
| recall | ``must_alert`` labels hit by an alert / ``must_alert`` labels |
| precision | hit alerts / (alerts - duplicates); an alert can hit several labels |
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
    outcome: str  # "hit" | "duplicate" | "false_positive" | "unlabelled"
    labels: list[str]  # every label the alert matched (keys)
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
    labelled: bool = True
    missed: list[str] = field(default_factory=list)
    outside_window: list[str] = field(default_factory=list)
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


def _overlaps(lb: Label, windows: Sequence[tuple[datetime, datetime]]) -> bool:
    lo, hi = lb.window
    return any(lo <= w_hi and w_lo <= hi for w_lo, w_hi in windows)


def split_labels(
    labels: Iterable[Label], windows: Sequence[tuple[datetime, datetime]]
) -> tuple[list[Label], list[Label]]:
    """(in scope, outside window). In scope: the label starts inside a replayed window.
    Outside window: its match window touches a replay but it starts outside it (e.g. before
    the first recording); such labels still absorb matching alerts (no false positive) but
    are not counted in recall, and are listed so they are never dropped silently. Labels for
    other days are ignored."""
    inside: list[Label] = []
    outside: list[Label] = []
    for lb in labels:
        if any(lo <= lb.start <= hi for lo, hi in windows):
            inside.append(lb)
        elif _overlaps(lb, windows):
            outside.append(lb)
    return inside, outside


def labels_in(labels: Iterable[Label], windows: Sequence[tuple[datetime, datetime]]) -> list[Label]:
    """Labels whose start falls inside a replayed window."""
    return split_labels(labels, windows)[0]


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def compute(
    alerts: Iterable[Alert],
    labels: Iterable[Label] | None,
    *,
    days: int = 1,
    claude_calls: int = 0,
    windows: Sequence[tuple[datetime, datetime]] | None = None,
) -> Metrics:
    """Score ``alerts``. ``labels=None`` (no labels file): counts only, and recall,
    precision, lead time and duplicates are ``None`` (shown as n/a), never 0.

    One alert can satisfy several labels (a market-wide alert names each member): every
    label it matches is credited, so the result does not depend on alert order. An alert is
    a *hit* if it is the first to match at least one must-alert label, a *duplicate* if every
    must-alert label it matches was already hit, else a *false positive*.
    Precision = hit alerts / (alerts - duplicates), so it never exceeds 1."""
    rows = counted(alerts)
    days = max(1, days)
    interrupts = sum(1 for a in rows if a.tier is Tier.INTERRUPT)
    base: dict[str, Any] = dict(
        days=days,
        alerts=len(rows),
        interrupts=interrupts,
        deferred=sum(1 for a in rows if a.deferred),
        alerts_per_day=round(len(rows) / days, 4),
        interrupts_per_day=round(interrupts / days, 4),
        claude_calls=claude_calls,
        claude_calls_per_day=round(claude_calls / days, 4),
    )
    if labels is None:
        return Metrics(
            **base,
            recall=None,
            precision=None,
            lead_time_median=None,
            duplicates=0,
            duplicate_rate=None,
            must_labels=0,
            must_hit=0,
            labelled=False,
            outcomes=[_outcome(a, "unlabelled", []) for a in rows],
        )
    all_labels = list(labels)
    outside: list[Label] = []
    if windows is not None:
        scope, outside = split_labels(all_labels, windows)
    else:
        scope = all_labels
    must = [lb for lb in scope if lb.must_alert]
    matchable_must = must + [lb for lb in outside if lb.must_alert]
    negatives = [lb for lb in scope + outside if not lb.must_alert]
    first_hit: dict[str, datetime] = {}
    outcomes: list[AlertOutcome] = []
    duplicates = 0
    hit_alerts = 0
    for a in rows:
        hits = [lb for lb in matchable_must if match(a, lb)]
        fresh = [lb for lb in hits if lb.key not in first_hit]
        for lb in fresh:
            first_hit[lb.key] = alert_time(a)
        if fresh:
            hit_alerts += 1
            outcomes.append(_outcome(a, "hit", [lb.key for lb in hits]))
        elif hits:
            duplicates += 1
            outcomes.append(_outcome(a, "duplicate", [lb.key for lb in hits]))
        else:
            neg = [lb.key for lb in negatives if match(a, lb)]
            outcomes.append(_outcome(a, "false_positive", neg))
    leads = [
        (first_hit[lb.key] - lb.start).total_seconds() / 60 for lb in must if lb.key in first_hit
    ]
    must_hit = sum(1 for lb in must if lb.key in first_hit)
    return Metrics(
        **base,
        recall=_ratio(must_hit, len(must)),
        precision=_ratio(hit_alerts, len(rows) - duplicates),
        lead_time_median=round(statistics.median(leads), 2) if leads else None,
        duplicates=duplicates,
        duplicate_rate=_ratio(duplicates, len(rows)),
        must_labels=len(must),
        must_hit=must_hit,
        missed=[f"{lb.key} {lb.what}".strip() for lb in must if lb.key not in first_hit],
        outside_window=[f"{lb.key} {lb.what}".strip() for lb in outside],
        false_positives=[o for o in outcomes if o.outcome == "false_positive"],
        outcomes=outcomes,
    )


def _outcome(a: Alert, outcome: str, labels: list[str]) -> AlertOutcome:
    return AlertOutcome(
        id=a.id,
        at=alert_time(a).isoformat(),
        tier=a.tier.value,
        kind=a.kind.value,
        tickers=list(a.tickers),
        outcome=outcome,
        labels=labels,
        reason=a.reason,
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
        f"| must-alert recall | {fmt(m.recall)} ({m.must_hit}/{m.must_labels}) |"
        if m.labelled
        else "| must-alert recall | n/a (no labels) |",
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
    if m.outside_window:
        lines += ["## Labels outside the replay window (not scored)", ""]
        lines += [f"- {x}" for x in m.outside_window]
        lines.append("")
    return "\n".join(lines)
