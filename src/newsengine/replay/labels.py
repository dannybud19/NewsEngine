"""Labels: Danny's hand list of what really mattered on a recorded day (research 09 s7.5).

```yaml
- date: 2026-12-16
  symbol: NVDA
  start: "2026-12-16T14:45:00Z"   # when it became knowable
  end: "2026-12-16T15:30:00Z"
  what: "preliminary revenue miss, -2.5% after the news"
  must_alert: true                # false = explicit negative: alerting here is noise
```

An alert matches a label when it names the label's symbol (any of its tickers, so a
market-wide alert matches each member) and its time is inside
``[start - 15 min, end + 60 min]``.

The file is read with a small built-in reader for exactly this shape (a list of flat
``key: value`` mappings, ``#`` comments, quoted or bare scalars), so no YAML library is added
(BUILD_PLAN 0.3). ``.json`` and ``.toml`` (``[[labels]]``) files work too.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from newsengine.models import Alert

BEFORE = timedelta(minutes=15)
AFTER = timedelta(minutes=60)


class LabelError(ValueError):
    """A labels file that cannot be read; the message names the line."""


@dataclass(frozen=True)
class Label:
    symbol: str
    start: datetime
    end: datetime
    what: str = ""
    must_alert: bool = True
    date: date | None = None

    @property
    def window(self) -> tuple[datetime, datetime]:
        return self.start - BEFORE, self.end + AFTER

    @property
    def key(self) -> str:
        return f"{self.symbol}@{self.start.isoformat()}"


def alert_time(alert: Alert) -> datetime:
    """When the alert reached Danny (or the digest): its creation time."""
    return alert.created_at


def match(alert: Alert, label: Label) -> bool:
    """Same symbol and alert time within ``[start - 15 min, end + 60 min]``."""
    symbols = {t.upper() for t in [*alert.tickers, *alert.members]}
    if label.symbol not in symbols:
        return False
    lo, hi = label.window
    return lo <= alert_time(alert) <= hi


# ------------------------------------------------------------------ reading
def _scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return None
    if s[0] in "\"'":
        q = s[0]
        end = s.find(q, 1)
        if end < 0:
            raise ValueError(f"unclosed quote in {raw!r}")
        return s[1:end]
    if " #" in s:
        s = s.split(" #", 1)[0].rstrip()
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    return s


def parse_yaml_list(text: str) -> list[dict[str, Any]]:
    """A YAML list of flat mappings (the labels shape). Anything else raises LabelError."""
    items: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped == "---":
            continue
        body = stripped
        if stripped.startswith("- ") or stripped == "-":
            current = {}
            items.append(current)
            body = stripped[1:].strip()
            if not body:
                continue
        elif current is None:
            raise LabelError(f"line {n}: expected a list item starting with '- '")
        key, sep, value = body.partition(":")
        if not sep or not key.strip():
            raise LabelError(f"line {n}: expected 'key: value', got {stripped!r}")
        try:
            current[key.strip()] = _scalar(value)
        except ValueError as exc:
            raise LabelError(f"line {n}: {exc}") from None
    return items


def _dt(value: Any, field: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise LabelError(f"{field}: not an ISO time: {value!r}") from None
    if dt.tzinfo is None:
        raise LabelError(f"{field}: needs a timezone (use Z for UTC): {value!r}")
    return dt.astimezone(UTC)


def _date(value: Any) -> date | None:
    if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
        return value
    return date.fromisoformat(str(value))


def label_from_dict(d: dict[str, Any]) -> Label:
    missing = [k for k in ("symbol", "start") if not d.get(k)]
    if missing:
        raise LabelError(f"label {d!r} is missing {', '.join(missing)}")
    start = _dt(d["start"], "start")
    end = _dt(d["end"], "end") if d.get("end") else start
    if end < start:
        raise LabelError(f"label {d['symbol']} ends before it starts")
    must = d.get("must_alert", True)
    if isinstance(must, str):
        must = must.strip().lower() in ("true", "yes", "1")
    return Label(
        symbol=str(d["symbol"]).strip().upper(),
        start=start,
        end=end,
        what=str(d.get("what") or ""),
        must_alert=bool(must),
        date=_date(d.get("date")),
    )


def load_labels(path: Path) -> list[Label]:
    """Labels from ``.yaml``/``.yml`` (the subset above), ``.json`` (a list) or ``.toml``
    (``[[labels]]``), sorted by (start, symbol)."""
    text = Path(path).read_text(encoding="utf-8")
    suffix = Path(path).suffix.lower()
    raw: Any
    if suffix == ".json":
        raw = json.loads(text)
    elif suffix == ".toml":
        raw = tomllib.loads(text).get("labels", [])
    else:
        raw = parse_yaml_list(text)
    if not isinstance(raw, list):
        raise LabelError(f"{path}: expected a list of labels")
    labels = [label_from_dict(d) for d in raw]
    return sorted(labels, key=lambda lb: (lb.start, lb.symbol))
