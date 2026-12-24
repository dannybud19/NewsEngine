"""Terminal feed rendering: one line per event, rich markup (ARCH 13.1) [D-15, D-02].

``render(event, data)`` turns one stream event into a rich-markup string (``None`` for
frames with nothing to show). ``FeedState`` remembers connection and per-ticker staleness
and returns ONE loud warning line when the stream is down or every ticker is stale, and one
"back" line when that clears (D-02: never silently dead, never a quiet stale screen).

```
 14:31:05  NVDA   -5.2%  REG   US widens chip export curbs (Reuters, Bloomberg)       [alert]
 14:31:05  AAPL   +0.4%  REG   250.10                                                  [ticker]
 21:07:12  MSFT   +6.1%  POST  EXT low-conf  Q2 revenue beat; Azure growth 38%      [deferred]
 09:00:00  DIGEST while you were away: 3 items (MSFT, NVDA, AMZN)                      [digest]
```
"""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from typing import Any

from rich.markup import escape

from newsengine.models import Direction
from newsengine.wording import NO_LIVE_PRICE, leads_with_news, move_text, shown_direction

SESSION_TAG = {"regular": "REG", "pre": "PRE", "post": "POST", "closed": "CLSD"}
ALERT_MARKER = {
    "alert": "[bold red]\\[alert][/]",
    "alert_deferred": "[blue]\\[deferred][/]",
    "alert_updated": "[cyan]\\[updated][/]",
}
DIGEST_REASON = {
    "work_start": "start of work hours",
    "wake": "while you were away",
    "restart": "since the last run",
    "reconnect": "while offline",
    "on_demand": "catch-up",
}
MAX_DIGEST_ITEMS = 10


def _when(raw: Any, tz: tzinfo | None) -> str:
    """``HH:MM:SS`` in ``tz`` (the machine's local zone when None)."""
    if not raw:
        return "--:--:--"
    try:
        t = datetime.fromisoformat(str(raw))
    except ValueError:
        return "--:--:--"
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t.astimezone(tz).strftime("%H:%M:%S")


def _move(pct: Any) -> str:
    """Signed move, green up, red down, padded so columns line up."""
    if pct is None:
        return "   n/a"
    v = float(pct)
    colour = "green" if v > 0 else "red" if v < 0 else "white"
    return f"[{colour}]{f'{v:+.1f}%':>6}[/]"


def _alert_move(a: dict[str, Any]) -> str:
    """The number an alert leads with: the same rule as ``alerts.presentation.lead_text``."""
    if a.get("price_stale"):
        return f"[yellow]{NO_LIVE_PRICE}[/]"
    after_bell = a.get("reference_type") == "session_close"
    day, since = a.get("move_prev_close_pct" if after_bell else "move_pct"), None
    if a.get("ladder_level") is None:  # a price step leads with the day's move
        since = a.get("move_since_news_pct")
    early = a.get("kind") == "early_move"
    if not leads_with_news(day, since, early_move=early):
        return _move(a.get("move_pct"))
    way = shown_direction(day, since, early_move=early)
    colour = {None: "white", Direction.UP: "green", Direction.DOWN: "red"}[way]
    return f"[{colour}]{move_text(day, since, early_move=early)}[/]"


def _session(raw: Any) -> str:
    return f"{SESSION_TAG.get(str(raw), str(raw).upper()):<4}"


def _alert(event: str, a: dict[str, Any], tz: tzinfo | None) -> str:
    when = _when(a.get("updated_at") if event == "alert_updated" else a.get("created_at"), tz)
    tickers = "/".join(a.get("tickers") or ["?"])
    tags: list[str] = []
    if a.get("kind") == "market_wide":
        tags.append("[bold]market-wide[/]")
    if a.get("extended"):
        tags.append("[bold yellow]EXT[/]")
    if a.get("confidence") == "low":
        tags.append("[yellow]low-conf[/]")
    if a.get("corroboration") == "single_source":
        tags.append("[magenta]unconfirmed[/]")  # single-source story [O-38]
    reason = escape(str(a.get("reason") or ""))
    outlets = [s.get("outlet") for s in a.get("sources") or [] if s.get("outlet")]
    if outlets:
        reason += escape(f" ({', '.join(dict.fromkeys(outlets))})")
    parts = [
        f"[dim]{when}[/]",
        f"[bold]{escape(tickers):<5}[/]",
        _alert_move(a),
        _session(a.get("session")),
        *tags,
        reason,
        ALERT_MARKER.get(event, f"\\[{event}]"),
    ]
    return "  ".join(p for p in parts if p)


def _ticker_line(v: dict[str, Any], tz: tzinfo | None, marker: str) -> str:
    price = v.get("price")
    tags = []
    if v.get("extended"):
        tags.append("[bold yellow]EXT[/]")
    if price is None:
        tags.append("[yellow]no price yet[/]")
    elif v.get("stale"):
        age = v.get("age_s")
        mins = f" {int(float(age) // 60)}m" if age is not None else ""
        tags.append(f"[yellow]stale{mins}[/]")
    parts = [
        f"[dim]{_when(v.get('as_of'), tz)}[/]",
        f"[bold]{escape(str(v.get('symbol', '?'))):<5}[/]",
        _move(v.get("move_day_pct")),
        _session(v.get("session")),
        "" if price is None else f"{float(price):.2f}",
        *tags,
        marker,
    ]
    return "  ".join(p for p in parts if p)


def _digest(d: dict[str, Any], tz: tzinfo | None) -> str:
    items = d.get("items") or []
    reason = DIGEST_REASON.get(str(d.get("reason")), str(d.get("reason") or "digest"))
    tickers = list(dict.fromkeys(i.get("ticker", "?") for i in items))
    head = (
        f"[dim]{_when(d.get('created_at'), tz)}[/]  [bold]DIGEST[/] {escape(reason)}: "
        f"{len(items)} item{'' if len(items) == 1 else 's'}"
    )
    if tickers:
        head += f" ({escape(', '.join(tickers))})"
    elif d.get("note"):
        head += f" [dim]({escape(str(d['note']))})[/]"
    lines = [f"{head}  [bold]\\[digest][/]"]
    for i in items[:MAX_DIGEST_ITEMS]:
        tag = "  [magenta]unconfirmed[/]" if i.get("unconfirmed") else ""
        mv = "" if i.get("move_pct") is None else f"  {_move(i['move_pct'])}"
        if i.get("move_text"):
            mv = f"  {escape(str(i['move_text']))}"
        text = escape(str(i.get("one_line") or i.get("headline") or ""))
        if i.get("urls"):
            mv = ""
            for url, move in zip(i["urls"], i["moves_pct"], strict=True):
                text += f"  {escape(url)}"
                if move is not None:
                    text += f" {_move(move)}"
        lines.append(
            f"          - [bold]{escape(str(i.get('ticker', '?'))):<5}[/]{mv}  {text}{tag}"
        )
    if len(items) > MAX_DIGEST_ITEMS:
        lines.append(f"          ... and {len(items) - MAX_DIGEST_ITEMS} more (GET /digest)")
    return "\n".join(lines)


def _status(s: dict[str, Any], tz: tzinfo | None) -> str:
    kind = str(s.get("kind") or "status")
    when = _when(s.get("at") or s.get("ts"), tz)
    detail = ", ".join(
        f"{k}={v}" for k, v in s.items() if k not in ("kind", "at") and not isinstance(v, dict)
    )
    style = "dim"
    if kind in ("offline", "catchup_failed"):
        style = "bold yellow"
    elif kind == "staleness" and s.get("stale"):
        style = "yellow"
    return f"[dim]{when}[/]  [{style}]status: {escape(kind)} {escape(detail)}[/]"


def render(event: str, data: Any, *, tz: tzinfo | None = None) -> str | None:
    """One stream event as rich markup (``None`` = nothing worth a line)."""
    if not event or data is None:
        return None
    if event in ALERT_MARKER:
        return _alert(event, data, tz)
    if event == "ticker":
        return _ticker_line(data, tz, "[dim]\\[ticker][/]")
    if event == "snapshot":
        tickers = data.get("tickers") or []
        lines = [f"[bold]connected[/]: {len(tickers)} tickers  [dim]\\[snapshot][/]"]
        lines += [_ticker_line(v, tz, "") for v in tickers]
        return "\n".join(lines)
    if event == "digest":
        return _digest(data, tz)
    if event == "status":
        return _status(data, tz)
    if event == "resync":
        return "[bold yellow]missed too much while disconnected: fetching the digest[/]"
    return f"[dim]{escape(event)}: {escape(str(data))[:200]}[/]"


# ---------------------------------------------------------------- loud lines
DOWN = (
    "[bold white on red] STREAM DOWN [/] [red]{reason}. Retrying in {delay:.0f}s (backing off "
    "to 30s); the lines above may be out of date.[/]"
)
BACK = "[bold white on green] STREAM BACK [/] reconnected"
ALL_STALE = (
    "[bold black on yellow] ALL {n} TICKERS STALE [/] "
    "[yellow]no fresh prices from any provider; check GET /health[/]"
)
FRESH_AGAIN = "[green]prices fresh again[/]"


class FeedState:
    """Connection and staleness memory, so each loud line is printed once per episode."""

    def __init__(self) -> None:
        self.down = False
        self.stale: dict[str, bool] = {}
        self.all_stale_warned = False

    def disconnected(self, reason: str, delay: float) -> str | None:
        if self.down:
            return None
        self.down = True
        return DOWN.format(reason=escape(reason), delay=delay)

    def connected(self) -> str | None:
        if not self.down:
            return None
        self.down = False
        return BACK

    def apply(self, event: str, data: Any) -> str | None:
        """Track staleness; return a loud line when every ticker went stale (or came back)."""
        if not isinstance(data, dict):
            return None
        if event == "snapshot":
            self.stale = {
                str(v["symbol"]): bool(v.get("stale", True)) for v in data.get("tickers") or []
            }
        elif event == "ticker" and "symbol" in data:
            self.stale[str(data["symbol"])] = bool(data.get("stale", False))
        elif event == "status" and data.get("kind") == "staleness" and "ticker" in data:
            self.stale[str(data["ticker"])] = bool(data.get("stale"))
        else:
            return None
        all_stale = bool(self.stale) and all(self.stale.values())
        if all_stale and not self.all_stale_warned:
            self.all_stale_warned = True
            return ALL_STALE.format(n=len(self.stale))
        if not all_stale and self.all_stale_warned:
            self.all_stale_warned = False
            return FRESH_AGAIN
        return None
