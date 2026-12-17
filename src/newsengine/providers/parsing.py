"""Text and time parsing shared by the adapters and ``news.normalise`` (ARCH 7.1, 9.1).

Lives in the providers layer so adapters can trim snippets and parse timestamps without
importing the news layer above them (ARCH 2.1); ``news.normalise`` re-exports both.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

SNIPPET_MAX = 400  # O-32: headline + snippet + URL only, never the body
_WS = re.compile(r"\s+")


def trim_snippet(text: str | None, limit: int = SNIPPET_MAX) -> str | None:
    """Plain text, whitespace collapsed, at most ``limit`` chars (cut on a word boundary)."""
    if not text:
        return None
    t = re.sub(r"<[^>]+>", " ", text)
    t = _WS.sub(" ", unicodedata.normalize("NFKC", t)).strip()
    if not t:
        return None
    if len(t) <= limit:
        return t
    cut = t[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip() + "\u2026"


# ------------------------------------------------------------------ timestamps

_UNIX = re.compile(r"^\d+(?:\.\d+)?$")  # "1797541530" or "1797541530.5"
_AV = re.compile(r"^\d{8}T\d{4}(\d{2})?$")


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_ts(value: str | int | float | datetime, fmt_hint: str | None = None) -> datetime:
    """Parse a provider timestamp to tz-aware UTC.

    Hints: ``unix`` (seconds, ms detected), ``rfc3339``, ``rfc822``, ``av`` (Alpha Vantage
    ``YYYYMMDDTHHMMSS``, UTC). Without a hint the format is detected. Naive values are taken
    as UTC (every provider we use documents UTC). Raises ``ValueError`` when unparseable.
    """
    if isinstance(value, datetime):
        return _aware(value)
    if fmt_hint == "unix" or isinstance(value, int | float):
        n = float(value)
        if n > 1e11:  # milliseconds
            n /= 1000.0
        return datetime.fromtimestamp(n, tz=UTC)
    text = str(value).strip()
    if not text:
        raise ValueError("empty timestamp")
    if fmt_hint == "av" or _AV.match(text):
        fmt = "%Y%m%dT%H%M%S" if len(text) == 15 else "%Y%m%dT%H%M"
        return datetime.strptime(text, fmt).replace(tzinfo=UTC)
    if _UNIX.match(text):
        return parse_ts(float(text), "unix")
    if fmt_hint == "rfc822" or (text[:3].isalpha() and "," in text[:5]):
        try:
            return _aware(parsedate_to_datetime(text))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"bad RFC 822 timestamp {text!r}") from exc
    try:
        return _aware(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        try:
            return _aware(parsedate_to_datetime(text))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"unparseable timestamp {text!r}") from exc
