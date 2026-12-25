"""A small stand-in for the engine: the real UI files, answers built from the real response
models, and an event stream the test writes to. It can lose the network, freeze, die and come
back on the same port, so every rare state can be looked at without waiting for it."""

from __future__ import annotations

import contextlib
import json
import mimetypes
import queue
import random
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from newsengine.api.app import UI_DIR, UI_POLICY
from newsengine.api.schemas import (
    AlertView,
    PriceHistory,
    SessionPrice,
    StoryView,
    TickerDetail,
    TickerView,
)
from newsengine.models import Alert, DigestItem, PairedDigestItem, Session

NAMES = {
    "NVDA": "NVIDIA Corporation",
    "AAPL": "Apple Inc.",
    "MSFT": "Microsoft Corporation",
    "GOOGL": "Alphabet Inc.",
    "AMZN": "Amazon.com, Inc.",
}
CLOSES = {"NVDA": 180.0, "AAPL": 250.0, "MSFT": 480.0, "GOOGL": 300.0, "AMZN": 230.0}
WOBBLE = (0.0, 0.14, 0.08, 0.27, 0.2, 0.33, 0.21, 0.12, 0.24, 0.05, -0.06, 0.02)


class FakeEngine:
    def __init__(self, port: int = 0) -> None:
        # Today, 16:21 in London in winter: a live day as far as the page can tell.
        self.now = datetime.now(UTC).replace(hour=16, minute=21, second=0, microsecond=0)
        self.moves = {"NVDA": -0.8, "AAPL": 0.2, "MSFT": 0.4, "GOOGL": -0.1, "AMZN": -4.5}
        self.ticker_changes: dict[str, dict[str, Any]] = {}
        self.stories: dict[str, list[StoryView]] = {s: [] for s in NAMES}
        self.alerts: dict[str, Alert] = {}
        self.items: list[DigestItem | PairedDigestItem] = []
        self.item_changes: dict[str, Any] = {}
        self.health_changes: dict[str, Any] = {}
        self.alive = True
        self.full_day = False  # 441 prices from 09:00, as on a real afternoon
        self.frozen = False  # connected, but the engine behind it does not answer /healthz
        self.slow_once: dict[str, float] = {}  # path: seconds to hold the next answer back
        self.streams: list[queue.Queue[str | None]] = []
        self.connections: set[socket.socket] = set()
        self.port = port
        self.server: ThreadingHTTPServer | None = None
        self.start()

    # ------------------------------------------------------------ life
    def start(self) -> None:
        handler = type("Handler", (_Handler,), {"engine": self})
        ThreadingHTTPServer.allow_reuse_address = True
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self.server.daemon_threads = True
        self.server.block_on_close = False
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def stop(self) -> None:
        if self.server is None:
            return
        for q in self.streams:
            q.put(None)
        self.streams.clear()
        self.server.shutdown()
        for c in list(self.connections):  # a dead process keeps no connection open
            with contextlib.suppress(OSError):
                c.shutdown(socket.SHUT_RDWR)
        self.server.server_close()
        self.server = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def at(self, minutes: float) -> datetime:
        return self.now + timedelta(minutes=minutes)

    # ------------------------------------------------------------ data
    def story(self, sym: str, headline: str, ago: float, **more: Any) -> StoryView:
        outlets = more.pop("outlets", ["bloomberg"])
        sid = more.pop("id", f"st_{sym}_{len(self.stories[sym])}")
        url = more.pop("url", f"https://news.test/{sid}")
        one = len(outlets) == 1
        story = StoryView(
            id=sid,
            ticker=sym,
            headline=headline,
            one_line=headline,
            url=url,
            first_seen=self.at(-ago),
            last_seen=self.at(-ago),
            outlets=outlets,
            corroboration="single_source" if one else "confirmed",
            unconfirmed=one,
            sources=[{"url": url, "headline": headline, "outlet": o} for o in outlets],
            **{"event_type": "security_incident", "status": "open", "score": 40.0, **more},
        )
        self.stories[sym].append(story)
        return story

    def alert(self, sym: str, move: float | None, ago: float, **more: Any) -> Alert:
        story: StoryView | None = more.pop("story", None)
        aid = more.pop("id", f"al_{len(self.alerts)}")
        base: dict[str, Any] = {
            "id": aid,
            "tier": "interrupt",
            "kind": "price_only",
            "tickers": [sym],
            "story_id": story.id if story else None,
            "session_day": self.now.date(),
            "move_pct": move,
            "move_prev_close_pct": move,
            "ref_price": CLOSES[sym],
            "reference_type": "prev_regular_close",
            "price": round(CLOSES[sym] * (1 + (move or 0) / 100), 2),
            "session": "regular",
            "direction": "down" if (move or 0) < 0 else "up",
            "ladder_level": None if story and more.get("kind", "price_only") != "price_only" else 4,
            "corroboration": story.corroboration if story else None,
            "reason": story.headline if story else "No clear news yet.",
            "reason_status": "unsummarised" if story else "no_catalyst",
            "url": story.url if story else None,
            "sources": story.sources if story else [],
            "created_at": self.at(-ago),
            "updated_at": self.at(-ago),
        }
        a = Alert.model_validate({**base, **more})
        self.alerts[a.id] = a
        return a

    def item(self, a: Alert, **more: Any) -> DigestItem:
        base: dict[str, Any] = {
            "ticker": a.tickers[0],
            "headline": a.reason,
            "one_line": a.reason,
            "url": a.url,
            "unconfirmed": a.unconfirmed,
            "deferred": a.deferred,
            "story_id": a.story_id,
            "alert_id": a.id,
            "tier": a.tier,
            "move_pct": a.move_pct,
        }
        kind = PairedDigestItem if "moves_pct" in more else DigestItem
        found = kind.model_validate({**base, **more})
        self.items.append(found)
        return found

    def ticker(self, sym: str) -> TickerView:
        move = self.moves[sym]
        base: dict[str, Any] = {
            "symbol": sym,
            "company": NAMES[sym],
            "price": round(CLOSES[sym] * (1 + move / 100), 2),
            "as_of": self.at(-1),
            "age_s": 60.0,
            "stale": False,
            "freshness": "fresh",
            "provider": "finnhub",
            "session": "regular",
            "session_label": "regular",
            "move_day_pct": move,
            "ref_price": CLOSES[sym],
            "confidence": "high",
        }
        return TickerView.model_validate({**base, **self.ticker_changes.get(sym, {})})

    def detail(self, sym: str) -> TickerDetail:
        day = self.now - timedelta(hours=24)  # as in ``views.py``
        mine = [a for a in self.alerts.values() if sym in a.tickers and a.created_at >= day]
        last = max(mine, key=lambda a: a.updated_at, default=None)
        top = sorted(self.stories[sym], key=lambda s: -(s.score or 0))[:3]
        why, source = (last.reason, "alert") if last else (None, None)
        if last is None and top:
            why, source = top[0].one_line, "story"
        return TickerDetail(
            **self.ticker(sym).model_dump(),
            why=why,
            why_source=source,
            top_stories=top,
            last_alert=None if last is None else AlertView.of(last),
        )

    def prices(self, sym: str) -> PriceHistory:
        """From 13:00: pre-market, the open at 14:30, and the day's move from 16:01."""
        if self.ticker(sym).price is None:
            return PriceHistory(symbol=sym, points=[])
        if self.full_day:
            return PriceHistory(symbol=sym, points=self._walk(sym))
        points = []
        for i in range(200):
            t = self.at(i - 200)
            late = i >= 180 or (i >= 100 and abs(self.moves[sym]) < 2)
            pct = WOBBLE[(i // 7) % len(WOBBLE)] + (self.moves[sym] if late else 0)
            if i == 199:
                pct = self.moves[sym]
            session = "pre" if i < 89 else "regular"
            points.append(SessionPrice(t=t, p=round(CLOSES[sym] * (1 + pct / 100), 2), s=session))
        return PriceHistory(symbol=sym, points=points)

    def _walk(self, sym: str) -> list[SessionPrice]:
        """A made-up day that looks like one: small noise all the time, wider after the open,
        and for a stock that moved a lot a fall from 16:01 that slows down."""
        rng, end, n = random.Random(f"{sym} {self.moves[sym]}"), self.moves[sym], 441
        cliff = abs(end) >= 3
        walk, level = [], 0.0
        for i in range(n):
            level = level * 0.985 + rng.gauss(0, 0.012 if i < 330 else 0.032)
            drift = 0.0 if cliff else end * max(0.0, (i - 120) / (n - 121)) ** 1.4
            if cliff and i >= n - 21:
                drift = (end - 0.1) * (1 - 0.82 ** (i - n + 22))
            walk.append(drift + level)
        off = end - walk[-1]
        points = []
        for i, pct in enumerate(walk):
            pct += off * (max(0, i - n + 40) / 39)
            price = round(CLOSES[sym] * (1 + pct / 100), 2)
            session = "pre" if i < 330 else "regular"
            points.append(SessionPrice(t=self.at(i - n), p=price, s=session))
        return points

    # ------------------------------------------------------------ whole days, all invented
    def busy_day(self) -> None:
        self.full_day = True
        self.moves = {"NVDA": -2.6, "AAPL": 0.2, "MSFT": 1.4, "GOOGL": -0.1, "AMZN": -4.5}
        outage = "Amazon Web Services outage disrupts major websites and payment providers"
        news: list[tuple[float, str, list[str], dict[str, Any]]] = [
            (18, outage, ["bloomberg"], {"heavy": True}),
            (24, "AWS says error rates are elevated in US-EAST-1, engineers engaged",
             ["cnbc", "reuters"], {"heavy": True}),
            (61, "Amazon signs multi-year cloud agreement with a European carmaker",
             ["reuters", "cnbc", "wsj"], {"event_type": "big_deal", "heavy": True}),
            (75, "Why Amazon stock could double, according to one analyst", ["fool"],
             {"event_type": "opinion"}),
            (108, "Amazon to add 2,000 warehouse robots in Germany", ["reuters"], {}),
            (112, "Jefferies raises Amazon price target to 275 dollars", ["benzinga"], {}),
            (155, "Amazon pharmacy expands same-day delivery to 20 cities", ["cnbc"], {}),
            (171, "EU regulators ask rivals about Amazon marketplace terms", ["ft", "reuters"], {}),
            (190, "Amazon Prime Video ad load to rise in 2027, memo says", ["wsj"], {}),
            (201, "Amazon director sells 4,100 shares under a planned program", ["sec"],
             {"event_type": "insider"}),
            (222, "Amazon opens second quantum computing centre in Pasadena", ["techcrunch"], {}),
            (246, "Kuiper launch moved to Friday because of high winds", ["theverge"], {}),
            (268, "Amazon grocery unit names new head of supply chain", ["reuters"], {}),
            (290, "Three big tech stocks to hold for a decade", ["fool"],
             {"event_type": "opinion"}),
            (313, "Amazon in talks to lease more office space in Dublin", ["bloomberg"], {}),
            (344, "Amazon Music raises family plan price in Britain", ["businessinsider"], {}),
            (371, "Union calls one-day strike at Amazon site in Coventry", ["ft"], {}),
            (402, "Amazon to report holiday sales figures next week", ["marketwatch"], {}),
        ]  # fmt: skip
        made = [
            self.story("AMZN", text, ago, outlets=outlets, **{"event_type": "other", **more})
            for ago, text, outlets, more in news
        ]
        wins = "Microsoft wins 9 billion dollar Pentagon cloud contract"
        both = ["reuters", "bloomberg"]
        deal = self.story("MSFT", wins, 57, outlets=both, event_type="big_deal", heavy=True)
        chips = self.story("NVDA", "Nvidia supplier warns of slower chip orders into the spring",
                           82, outlets=["wsj"], event_type="guidance", heavy=True)  # fmt: skip
        self.story("AAPL", "Apple said to test a thinner MacBook Air for 2027", 96)
        self.item(
            self.alert("NVDA", -2.6, 79, story=chips, tier="digest", cause="possible",
                       reason=f"Possible cause (1 outlet): {chips.headline}")
        )  # fmt: skip
        self.item(
            self.alert("MSFT", 1.4, 55, story=deal, tier="digest_priority", kind="news_and_move",
                       cause="likely", reason=f"Likely cause: {deal.headline}")
        )  # fmt: skip
        self.alert("AMZN", -4.5, 17, story=made[0], cause="possible",
                   reason=f"Possible cause (1 outlet): {outage}")  # fmt: skip

    def quiet_day(self) -> None:
        self.full_day = True
        self.moves = {"NVDA": 0.6, "AAPL": 0.2, "MSFT": -0.3, "GOOGL": -0.1, "AMZN": 0.4}
        self.story("NVDA", "Nvidia opens a research lab in Taipei", 250, outlets=["reuters"],
                   event_type="other")  # fmt: skip
        self.story("AAPL", "Apple said to test a thinner MacBook Air for 2027", 96,
                   event_type="product")  # fmt: skip
        self.story("AAPL", "Why Apple stock could double, according to one analyst", 210,
                   outlets=["fool"], event_type="opinion")  # fmt: skip

    def weekend(self) -> None:
        """Turn the day into last Friday, whole and with after-hours, and look at it on Saturday
        at 11:20. Call it on a new engine, before ``busy_day`` or ``quiet_day``."""
        while self.now.weekday() != 4:
            self.now -= timedelta(days=1)

    def to_saturday(self) -> None:
        friday, lines = self.now, {s: self.prices(s) for s in NAMES}
        for sym, line in lines.items():
            rng, last, off = random.Random(sym), line.points[-1], 0.0
            for i in range(1, 280):
                off = off * 0.97 + rng.gauss(0, 0.0004)
                p = round(last.p * (1 + off * (1 - i / 279)), 2)
                line.points.append(SessionPrice(t=self.at(i - 1), p=p, s=Session.REGULAR))
            for i in range(280, 516, 5):  # 21:00 to 00:55, sparser
                line.points.append(SessionPrice(t=self.at(i - 1), p=last.p, s=Session.POST))
        self.prices = lines.__getitem__  # type: ignore[method-assign]
        thursday = (friday - timedelta(days=1)).replace(hour=21, minute=0)
        self.now = (friday + timedelta(days=1)).replace(hour=11, minute=20)
        closed = {"session": "closed", "session_label": "closed", "ref_time": thursday,
                  "as_of": lines["AMZN"].points[-1].t}  # fmt: skip
        self.ticker_changes = {s: closed for s in NAMES}
        monday = (self.now + timedelta(days=2)).replace(hour=9, minute=0)
        self.health_changes = {"next_session_change": monday.isoformat()}

    def next_week(self, days: int, hour: int, minute: int) -> None:
        """After ``to_saturday``: ``days`` later, with an hour and a half of new prices, or with
        Friday's until 09:00."""
        self.now = (self.now + timedelta(days=days)).replace(hour=hour, minute=minute)
        opens = self.now.replace(hour=14, minute=30)
        self.health_changes["next_session_change"] = opens.isoformat()
        if hour < 9:
            old = {"session": "pre", "session_label": "pre", "stale": True, "freshness": "dead"}
            self.ticker_changes = {s: {**c, **old} for s, c in self.ticker_changes.items()}
            return
        friday = {s: self.prices(s).points[-1].p for s in NAMES}
        lines = {}
        for sym, close in friday.items():
            rng, off, points = random.Random(f"{sym}{days}"), 0.0, []
            for i in range(90):
                off = off * 0.98 + rng.gauss(0, 0.0004)
                p = round(close * (1 + off), 2)
                points.append(SessionPrice(t=self.at(i - 90), p=p, s=Session.PRE))
            lines[sym] = PriceHistory(symbol=sym, points=points)
            self.ticker_changes[sym] = {
                "session": "pre", "session_label": "pre", "as_of": self.at(-1), "ref_price": close,
                "price": points[-1].p, "move_day_pct": (points[-1].p / close - 1) * 100,
                "ref_time": self.now.replace(hour=21, minute=0) - timedelta(days=days + 1),
            }  # fmt: skip
        self.prices = lines.__getitem__  # type: ignore[method-assign]

    def health(self) -> dict[str, Any]:
        base = {
            "version": "0.1.0",
            "now": self.now.isoformat(),
            "started_at": self.at(-300).isoformat(),
            "next_session_change": self.now.replace(hour=21, minute=0).isoformat(),
            "degraded": False,
            "network": {"offline": False, "offline_since": None},
            "providers": [
                {
                    "name": "finnhub",
                    "kind": "price",
                    "breaker": "closed",
                    "last_ok": self.at(-1).isoformat(),
                    "consecutive_failures": 0,
                    "last_error": None,
                },
                {
                    "name": "alpaca",
                    "kind": "price",
                    "breaker": "open",
                    "last_ok": self.at(-40).isoformat(),
                    "consecutive_failures": 5,
                    "last_error": "429 too many requests",
                },
                {"name": "marketaux", "kind": "news", "enabled": False, "last_ok": None},
            ],
            "tickers": [],
            "store": {"mode": "memory", "ok": True},
            "summariser": {"enabled": False},
            "held_moves": {},
        }
        return {**base, **self.health_changes}

    # ------------------------------------------------------------ stream
    def push(self, event: str, payload: Any) -> None:
        data = payload.model_dump_json() if hasattr(payload, "model_dump_json") else None
        text = f"event: {event}\ndata: {data or json.dumps(payload)}\n\n"
        for q in self.streams:
            q.put(text)

    def answer(self, path: str, query: dict[str, list[str]]) -> Any:
        parts = path.strip("/").split("/")
        if path == "/health":
            return self.health()
        if path == "/tickers":
            return [self.ticker(s).model_dump(mode="json") for s in NAMES]
        if parts[0] == "tickers" and len(parts) == 3:
            line = self.prices(parts[1])
            if since := query.get("since"):
                start = datetime.fromisoformat(since[0])
                line = line.model_copy(update={"points": [p for p in line.points if p.t >= start]})
            return line.model_dump(mode="json")
        if parts[0] == "tickers":
            return self.detail(parts[1]).model_dump(mode="json")
        if path == "/stories":
            asked = query.get("ticker", list(NAMES))
            day = self.now - timedelta(hours=24)
            items = [s for sym in asked for s in self.stories[sym] if s.last_seen >= day]
            items = items[: int(query["limit"][0])]
            return {"items": [s.model_dump(mode="json") for s in items], "count": len(items)}
        if path == "/alerts":
            rows = [AlertView.of(a).model_dump(mode="json") for a in self.alerts.values()]
            return {"items": rows, "count": len(rows), "next_after_seq": None}
        if path == "/digest":
            assert query.get("since"), "without since the digest is all of history"
            items = [i.model_dump(mode="json") for i in self.items]
            return {"items": [{**i, **self.item_changes} for i in items], "note": None}
        return None


class _Handler(BaseHTTPRequestHandler):
    engine: FakeEngine
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.engine.connections.add(self.connection)

    def finish(self) -> None:
        self.engine.connections.discard(self.connection)
        with contextlib.suppress(OSError):
            super().finish()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send(self, body: bytes, kind: str, status: int = 200, ui: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        if ui:
            self.send_header("Content-Security-Policy", UI_POLICY)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        engine = self.engine
        url = urlsplit(self.path)
        try:
            if url.path.startswith("/ui/"):
                file = UI_DIR / (url.path.removeprefix("/ui/") or "index.html")
                kind = mimetypes.guess_type(file.name)[0] or "text/plain"
                self._send(file.read_bytes(), kind, ui=True)
            elif url.path == "/stream":
                self._stream()
            elif url.path == "/healthz":
                self._send(b"{}", "application/json", 503 if engine.frozen else 200)
            else:
                found = engine.answer(url.path, parse_qs(url.query))
                time.sleep(engine.slow_once.pop(url.path, 0))
                body = json.dumps(found if found is not None else {"detail": "?"}).encode()
                self._send(body, "application/json", 200 if found is not None else 404)
        except OSError:
            self.close_connection = True

    def _stream(self) -> None:
        q: queue.Queue[str | None] = queue.Queue()
        self.engine.streams.append(q)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"retry: 3000\n\n")
        self.wfile.flush()
        self.close_connection = True
        while (text := q.get()) is not None:
            self.wfile.write(text.encode())
            self.wfile.flush()
