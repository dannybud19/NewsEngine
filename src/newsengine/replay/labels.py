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

KNOWN_KEYS = frozenset({"date", "symbol", "start", "end", "what", "must_alert"})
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


YamlItem = tuple[int, dict[str, Any], dict[str, int]]


def parse_yaml_items(text: str) -> list[YamlItem]:
    """(line of the ``-``, mapping, line of each key) for each item of a YAML list of flat
    mappings. Anything else raises LabelError naming the line."""
    items: list[YamlItem] = []
    current: dict[str, Any] | None = None
    lines: dict[str, int] = {}
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped == "---":
            continue
        body = stripped
        if stripped.startswith("- ") or stripped == "-":
            current, lines = {}, {}
            items.append((n, current, lines))
            body = stripped[1:].strip()
            if not body:
                continue
        elif current is None:
            raise LabelError(f"line {n}: expected a list item starting with '- '")
        key, sep, value = body.partition(":")
        if not sep or not key.strip():
            raise LabelError(f"line {n}: expected 'key: value', got {stripped!r}")
        if key.strip() in current:
            raise LabelError(f"line {n}: {key.strip()!r} given twice in one label")
        lines[key.strip()] = n
        try:
            current[key.strip()] = _scalar(value)
        except ValueError as exc:
            raise LabelError(f"line {n}: {exc}") from None
    return items


def parse_yaml_list(text: str) -> list[dict[str, Any]]:
    """A YAML list of flat mappings (the labels shape)."""
    return [d for _, d, _ in parse_yaml_items(text)]


def _dt(value: Any, field: str, where: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise LabelError(f"{where}: {field}: not an ISO time: {value!r}") from None
    if dt.tzinfo is None:
        raise LabelError(f"{where}: {field}: needs a timezone (use Z for UTC): {value!r}")
    return dt.astimezone(UTC)


def _date(value: Any, where: str) -> date | None:
    if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise LabelError(f"{where}: date: not an ISO date (YYYY-MM-DD): {value!r}") from None


def label_from_dict(
    d: dict[str, Any], where: str = "label", lines: dict[str, int] | None = None
) -> Label:
    """One label. Strict: unknown keys and anything but a real boolean for ``must_alert``
    are errors (a typo must never turn a must-alert label into a negative)."""
    item_where = where

    def at(key: str) -> str:
        """``<file> line N`` of that key when known (YAML), else the label's location."""
        if lines and key in lines and " line " in item_where:
            return item_where.rsplit(" line ", 1)[0] + f" line {lines[key]}"
        return item_where

    unknown = sorted(set(d) - KNOWN_KEYS)
    if unknown:
        raise LabelError(
            f"{at(unknown[0])}: unknown key {unknown[0]!r} "
            f"(allowed: {', '.join(sorted(KNOWN_KEYS))})"
        )
    missing = [k for k in ("symbol", "start") if not d.get(k)]
    if missing:
        raise LabelError(f"{where}: missing {', '.join(missing)}")
    start = _dt(d["start"], "start", at("start"))
    end = _dt(d["end"], "end", at("end")) if d.get("end") else start
    if end < start:
        raise LabelError(f"{at('end')}: end is before start (the label ends before it starts)")
    must = d.get("must_alert", True)
    if not isinstance(must, bool):
        raise LabelError(f"{at('must_alert')}: must_alert must be true or false, got {must!r}")
    return Label(
        symbol=str(d["symbol"]).strip().upper(),
        start=start,
        end=end,
        what=str(d.get("what") or ""),
        must_alert=must,
        date=_date(d.get("date"), at("date")),
    )


def load_labels(path: Path) -> list[Label]:
    """Labels from ``.yaml``/``.yml`` (the subset above), ``.json`` (a list) or ``.toml``
    (``[[labels]]``), sorted by (start, symbol)."""
    text = Path(path).read_text(encoding="utf-8")
    suffix = Path(path).suffix.lower()
    items: list[tuple[str, Any, dict[str, int] | None]]
    try:
        if suffix == ".json":
            raw: Any = json.loads(text)
        elif suffix == ".toml":
            raw = tomllib.loads(text).get("labels", [])
        else:
            items = [(f"{path} line {n}", d, ln) for n, d, ln in parse_yaml_items(text)]
            raw = None
    except LabelError as exc:
        raise LabelError(f"{path} {exc}") from None
    except ValueError as exc:  # JSON / TOML syntax
        raise LabelError(f"{path}: {exc}") from None
    if raw is not None:
        if not isinstance(raw, list):
            raise LabelError(f"{path}: expected a list of labels")
        items = [(f"{path} label #{i}", d, None) for i, d in enumerate(raw, 1)]
    for where, d, _ in items:
        if not isinstance(d, dict):
            raise LabelError(f"{where}: expected a mapping, got {d!r}")
    labels = [label_from_dict(d, where, ln) for where, d, ln in items]
    return sorted(labels, key=lambda lb: (lb.start, lb.symbol))
