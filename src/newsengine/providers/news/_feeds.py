"""Shared RSS/Atom parsing for the feed adapters (feedparser, offline: we pass the bytes)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import feedparser

from newsengine.providers.parsing import parse_ts
from newsengine.reliability.errors import BadData


@dataclass(frozen=True)
class FeedEntry:
    title: str
    link: str
    guid: str | None
    published: datetime | None
    summary: str | None
    source_title: str | None = None
    source_url: str | None = None
    categories: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


def _entry_time(entry: Any) -> datetime | None:
    for key in ("published", "updated", "pubDate"):
        value = entry.get(key)
        if value:
            try:
                return parse_ts(str(value))
            except ValueError:
                continue
    return None


def parse_feed(body: bytes | str) -> Iterator[FeedEntry]:
    """Entries of an RSS 2.0 or Atom document. Raises ``BadData`` on a non-feed body."""
    parsed = feedparser.parse(body)
    if parsed.get("bozo") and not parsed.get("entries"):
        raise BadData(f"unparseable feed: {parsed.get('bozo_exception')!r}")
    if not parsed.get("version") and not parsed.get("entries"):
        raise BadData("not an RSS/Atom document")
    for e in parsed.entries:
        link = e.get("link") or ""
        title = e.get("title") or ""
        if not link or not title:
            continue
        source = e.get("source") or {}
        cats = tuple(t.get("term", "") for t in e.get("tags", []) if t.get("term"))
        yield FeedEntry(
            title=str(title),
            link=str(link),
            guid=e.get("id") or e.get("guid"),
            published=_entry_time(e),
            summary=e.get("summary") or e.get("description"),
            source_title=source.get("title") if hasattr(source, "get") else None,
            source_url=source.get("href") if hasattr(source, "get") else None,
            categories=cats,
            raw=dict(e),
        )
