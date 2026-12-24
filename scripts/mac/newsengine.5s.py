#!/usr/bin/env python3
# <xbar.title>NewsEngine</xbar.title>
# <xbar.desc>A quiet dot. A missed alert stays by name until you choose Mark seen.</xbar.desc>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
"""NewsEngine in the Mac menu bar, through SwiftBar (https://github.com/swiftbar/SwiftBar).

NOT YET SEEN ON A MAC: only the text it prints is tested.

Every sentence about a move comes from the engine as it is. Standard library only, and written
for Python 3.9, because SwiftBar starts it with the Mac's own Python.
"""

import json
import os
import re
import sys
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote


def port(env):
    """The one line of ``.env`` that matters here, NE_API__PORT, or 8787."""
    try:
        found = re.findall(r"(?m)^\s*NE_API__PORT\s*=\s*[\"']?(\d+)", env.read_text("utf-8"))
    except (OSError, ValueError):
        found = []
    return found[-1] if found else "8787"


HERE = "http://127.0.0.1:" + port(Path(__file__).resolve().parents[2] / ".env")
BASE = os.environ.get("NEWSENGINE_URL", HERE).rstrip("/")
SEEN = Path(
    os.environ.get("NEWSENGINE_SEEN")
    or Path.home() / "Library" / "Application Support" / "NewsEngine" / "menubar-seen"
)
FRESH = timedelta(minutes=2)  # the reason stands in the menu bar this long
QUIET_ROWS = 5
TEXT = "symbolize=false emojize=false"
# straight to this computer, whatever proxy the Mac uses
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(path):
    with opener.open(BASE + path, timeout=2) as r:
        return json.load(r)


def when(text):
    """An ISO time as Python 3.9 can read it."""
    text = re.sub(r"\.(\d+)", lambda m: f".{m[1]:0<6.6}", str(text).strip()).replace("Z", "+00:00")
    t = datetime.fromisoformat(text)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)  # noqa: UP017


def clean(text):
    """One plain line: "|" starts SwiftBar's options, and "--" at the start a submenu."""
    text = "".join(" " if unicodedata.category(c)[0] == "C" else c for c in str(text or ""))
    text = " ".join(text.replace("|", "/").split())
    return text.lstrip("- ") if text.startswith("--") else text


def link(url):
    url = str(url or "")
    if not url.startswith(("https://", "http://")):
        return ""
    return " href=" + quote(url, safe=":/?#[]@!$&()*+,;=%~")


# ------------------------------------------------------------------ the move
# The same rules as newsengine/wording.py; tests/unit/golive/test_menu_bar.py compares them.
def pct(v):
    text = f"{v:+.1f}%"
    return "0.0%" if text in ("+0.0%", "-0.0%") else text


def move(a):
    """(the number to show, the whole text)."""
    if a.get("price_stale"):
        return None, "no live price"
    closed = a.get("reference_type") == "session_close"
    day = a.get("move_prev_close_pct") if closed else a.get("move_pct")
    news = a.get("move_since_news_pct")
    if news is not None and (a.get("kind") == "early_move" or (day is not None and day * news < 0)):
        return news, f"{pct(news)} since the news" + ("" if day is None else f" ({pct(day)} today)")
    if closed and a.get("move_pct") is not None:
        text = f"{pct(a['move_pct'])} since today's close"
        return a["move_pct"], text + ("" if day is None else f" ({pct(day)} today)")
    return day, "n/a" if day is None else f"{pct(day)} today"


def name(a):
    who = a.get("members") or a.get("tickers") or ["?"]
    return who[0] if len(who) == 1 else f"{who[0]} +{len(who) - 1}"


def badge(a):
    v = move(a)[0]
    if v is None:
        return name(a)
    arrow = "" if pct(v) == "0.0%" else "▲" if v > 0 else "▼"
    return f"{name(a)} {arrow}{pct(v).lstrip('+-')}"


# ------------------------------------------------------------------ what was missed
def seen_until(now):
    """Where "since you last looked" starts: at most a day back, the weekend too on a Monday."""
    start = now - timedelta(hours=72 if now.astimezone().weekday() == 0 else 24)
    try:
        seen = when(SEEN.read_text())
    except (OSError, ValueError):
        return start
    return seen if start < seen <= now else start


def mark_seen(at):
    at = when(at).isoformat()
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    new = SEEN.with_name(SEEN.name + ".new")
    new.write_text(at)
    os.replace(new, SEEN)


def named(a):
    """Held back at work: shown by name at once. Held back overnight: only counted, until the
    morning digest has brought it."""
    return not a.get("deferred") or bool((a.get("delivered") or {}).get("digest"))


def on_hold(health, state):
    """The engine's sentence about price alerts on hold, if it has one."""
    told = health.get("price_alerts")
    if told is not None:
        return told.get("why")
    if any(t.get("ref_provisional") for t in state):
        return "Price alerts on hold: previous close not confirmed yet."
    return None


def row(a, text, url, moved=None):
    head = f"{when(a['created_at']).astimezone():%H:%M}  {name(a)}  {moved or move(a)[1]}"
    print(f"{clean(head)} | {TEXT} font=Menlo href={BASE}/ui/")
    print(f"{clean(text)} | {TEXT} length=90 size=12{link(url)}")


def main():
    try:
        health = get("/health")
        now_text = health["now"]
        now = when(now_text)
        since = seen_until(now)
        q = "since=" + quote(since.isoformat())
        rows = get(f"/alerts?tier=interrupt&tier=digest_priority&tier=digest&limit=1000&{q}")
        digest, state = get(f"/digest?{q}")["items"], get("/state")
    except Exception as exc:
        print("NE off | color=gray")
        print("---")
        print(f"NewsEngine does not answer at {BASE} ({type(exc).__name__}).")
        print("Start it: make service, in the NewsEngine folder.")
        return
    alerts = {a["id"]: a for a in rows["items"] if when(a["created_at"]) > since}
    items = [(alerts[i["alert_id"]], i) for i in digest if i.get("alert_id") in alerts]
    sent = [a for a in alerts.values() if a["tier"] == "interrupt"]
    sent.sort(key=lambda a: when(a["created_at"]), reverse=True)
    held = [(a, i) for a, i in items if i["tier"] == "digest_priority"]
    quiet = [(a, i) for a, i in items if i["tier"] != "digest_priority"]
    marks = sent + [a for a, _ in held if named(a)]
    marks.sort(key=lambda a: when(a["created_at"]), reverse=True)
    hold = on_hold(health, state)

    if marks:
        newest = marks[0]
        title = badge(newest)
        if newest["tier"] == "interrupt" and now - when(newest["created_at"]) < FRESH:
            title += f"  {clean(newest.get('reason'))}"
        elif len(marks) > 1:
            title += f"  +{len(marks) - 1}"
        print(f"{clean(title)} | {TEXT} length=60")
    else:
        dot = "○" if hold or any(t.get("stale") for t in state) else "●"
        waiting = len(held) + len(quiet)
        print(f"{dot} {waiting}" if waiting else dot)
    print("---")
    if sent:
        print("Alerts")
        for a in sent:
            row(a, a.get("reason"), a.get("url"))
        print("---")
    if held:
        print("Held back")
        for a, i in held:
            row(a, i.get("one_line") or i.get("headline"), i.get("url"), i.get("move_text"))
        print("---")
    if quiet:
        print("Quieter")
        for a, i in quiet[:QUIET_ROWS]:
            row(a, i.get("one_line") or i.get("headline"), i.get("url"), i.get("move_text"))
        if len(quiet) > QUIET_ROWS:
            print(f"and {len(quiet) - QUIET_ROWS} more | href={BASE}/ui/")
        print("---")
    if not (sent or held or quiet):
        print("Nothing new.")
        print("---")
    for t in state:
        day = "" if t.get("move_day_pct") is None else pct(t["move_day_pct"])
        price = "no price" if t.get("price") is None else f"{t['price']:.2f}"
        old = "  old" if t.get("stale") and t.get("price") is not None else ""
        print(f"{t['symbol']:<6}{price:>9}{day:>8}{old} | font=Menlo trim=false")
    if hold:
        print(clean(hold))
    print("---")
    if sent or held or quiet:
        me = str(Path(__file__).resolve())
        act = f'bash="{me}" param1=seen param2={now_text} terminal=false refresh=true'
        print(f"Mark seen | {act}")
    print(f"Open NewsEngine | href={BASE}/ui/")


if __name__ == "__main__":
    if sys.argv[1:2] == ["seen"] and len(sys.argv) == 3:
        mark_seen(sys.argv[2])
    else:
        main()
