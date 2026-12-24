"""Realistic trading-day scenarios through the REAL engine (alert-correctness audit, 24 Dec 2026).

Everything between the HTTP layer and the bus is production code: adapters, normalise,
relevance, classify, cluster, score, gates, enrichment, compose, digest. Only the clock and
the HTTP answers are fake. There is NO Claude key, so reasons are the headline fallback that
Danny would see before he adds one (or when the budget is spent).

Tests marked ``KNOWN_BAD`` are strict xfails: each one was a wrong result of main f2752ad.
When a fix lands, the xfail turns into XPASS(strict) and the marker must be removed.

See what each day actually produced:  pytest <file> --runxfail -s -k <name>
Expectations 01 to 46 were written before the first run; the few changed afterwards say so.
Clustering here is lexical (HashingEmbedder), which is what a plain ``make install`` gives.
The whole file takes minutes, so it is ``slow``: it runs in ``make check-all``, not in
``make check``. Directly:  pytest tests/integration/test_scenarios.py -n 2
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import format_datetime
from typing import Any
from urllib.parse import parse_qs
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx
import pytest

from newsengine.alerts.composer import AlertComposer
from newsengine.bus.log import MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.cluster.embedder import HashingEmbedder
from newsengine.engine.pipeline import Engine
from newsengine.models import Alert
from newsengine.store.memory import InMemoryStore
from tests.fakes.market import FakeMarket, FakeNews, engine_settings, et, uk

pytestmark = pytest.mark.slow

LONDON = ZoneInfo("Europe/London")
WED, THU, FRI = (2026, 12, 16), (2026, 12, 17), (2026, 12, 18)
CIK = {"NVDA": "0001045810", "AAPL": "0000320193", "MSFT": "0000789019"}
HOST = {
    "Reuters": "reuters.com",
    "Bloomberg": "bloomberg.com",
    "CNBC": "cnbc.com",
    "WSJ": "wsj.com",
    "Motley Fool": "fool.com",
    "Zacks": "zacks.com",
    "Seeking Alpha": "seekingalpha.com",
    "Benzinga": "benzinga.com",
    "TechCrunch": "techcrunch.com",
    "Yahoo": "finance.yahoo.com",
}


def KNOWN_BAD(why: str) -> Any:
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=why)


# ------------------------------------------------------------------ the fake world
@dataclass(frozen=True)
class Filing:
    ticker: str
    at: datetime
    form: str = "8-K"
    items: tuple[tuple[str, str], ...] = ()


class World(FakeMarket):
    """FakeMarket plus late-indexed news, Google News search and SEC getcurrent."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__(clock)
        self.appears: dict[str, datetime] = {}  # url -> when the feed first serves it
        self.google: list[FakeNews] = []
        self.filings: list[Filing] = []
        self.stale_close: dict[str, float] = {}  # provider serves an unadjusted close

    def say(
        self,
        ticker: str,
        at: datetime,
        source: str,
        headline: str,
        summary: str = "",
        *,
        appears: datetime | None = None,
        google: bool = False,
    ) -> None:
        n = len(self.news) + len(self.google)
        slug = "-".join(headline.lower().split()[:6]).replace("'", "")
        url = f"https://www.{HOST.get(source, 'example.com')}/{at:%Y/%m/%d}/{slug}-{n}.html"
        item = FakeNews(ticker, at, headline, url, source, summary)
        if google:
            self.google.append(item)
        else:
            self.add_news(item)
        if appears is not None:
            self.appears[url] = appears

    def handle(self, request: httpx.Request) -> httpx.Response:
        host, now = request.url.host, self.clock.now()
        if host == "news.google.com" and not self.is_down(now):
            q = parse_qs(request.url.query.decode())["q"][0].lower()
            return httpx.Response(200, content=self._google(q, now).encode())
        if host == "www.sec.gov" and not self.is_down(now):
            form = parse_qs(request.url.query.decode())["type"][0]
            return httpx.Response(200, content=self._edgar(form, now).encode())
        if host == "data.sec.gov":
            return httpx.Response(200, json={"filings": {"recent": {}}})
        return super().handle(request)

    def prev_close(self, ticker: str, t: datetime) -> tuple[float, datetime]:
        close, at = super().prev_close(ticker, t)
        return self.stale_close.get(ticker, close), at

    def _company_news(self, q: dict[str, str], now: datetime) -> list[dict[str, Any]]:
        rows = super()._company_news(q, now)
        return [r for r in rows if self.appears.get(r["url"], now) <= now]

    def _google(self, q: str, now: datetime) -> str:
        """Items for the queried company; like the real search it does not judge relevance."""
        names = {
            "NVDA": "nvidia", "AAPL": "apple", "MSFT": "microsoft",
            "GOOGL": "alphabet", "AMZN": "amazon",
        }  # fmt: skip
        rows = "".join(
            f"<item><title>{escape(n.headline)} - {n.source}</title><link>{n.url}</link>"
            f"<guid>{n.url}</guid><pubDate>{format_datetime(n.published_at)}</pubDate>"
            f'<source url="https://www.{HOST[n.source]}">{n.source}</source></item>'
            for n in self.google
            if names[n.ticker] in q and n.published_at <= now
        )
        head = '<?xml version="1.0"?><rss version="2.0"><channel><title>g</title>'
        return f"{head}{rows}</channel></rss>"

    def _edgar(self, form: str, now: datetime) -> str:
        rows = ""
        for i, f in enumerate(self.filings):
            if f.form != form or f.at > now:
                continue
            acc = f"0001045810-26-{i:06d}"
            items = "&lt;br&gt;".join(f"Item {c}: {t}" for c, t in f.items)
            rows += (
                f"<entry><title>{form} - {f.ticker} CORP ({CIK[f.ticker]}) (Filer)</title>"
                f'<link rel="alternate" href="https://www.sec.gov/Archives/{acc}-index.htm"/>'
                f'<summary type="html">{items}</summary><updated>{f.at.isoformat()}</updated>'
                f"<id>urn:tag:sec.gov,2008:accession-number={acc}</id></entry>"
            )
        return (
            '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>x</title>'
            f"<id>x</id><updated>{now.isoformat()}</updated>{rows}</feed>"
        )


@dataclass
class Out:
    """What reached Danny."""

    pushes: list[tuple[datetime, Alert]] = field(default_factory=list)
    updates: list[tuple[datetime, Alert]] = field(default_factory=list)
    deferred: list[tuple[datetime, Alert]] = field(default_factory=list)
    digests: list[tuple[datetime, list[dict[str, Any]]]] = field(default_factory=list)
    rows: list[Alert] = field(default_factory=list)
    stories: list[Any] = field(default_factory=list)

    def screen(self) -> dict[str, Alert]:
        """Final text of every pushed alert (updates replace the first version)."""
        final = {a.id: a for _, a in self.pushes}
        final.update({a.id: a for _, a in self.updates if a.id in final})
        return final

    def text(self) -> str:
        return " || ".join(a.reason for a in self.screen().values())

    def digest_text(self) -> str:
        return " || ".join(f"{i['ticker']}: {i['headline']}" for _, d in self.digests for i in d)

    def show(self) -> None:
        def t(x: datetime) -> str:
            return x.astimezone(LONDON).strftime("%a %H:%M")

        for name in ("pushes", "updates", "deferred"):
            for at, a in getattr(self, name):
                msg = AlertComposer.message(a)
                print(f"  {name[:6]:<7}{t(at)} UK  {a.kind.value:<13} {msg}")
        for at, items in self.digests:
            print(f"  DIGEST {t(at)} UK  {len(items)} items")
            for i in items:
                print(f"     - {i['ticker']} {i['move_pct'] or 0:+.1f}%  {i['headline']}")
        quiet = [r for r in self.rows if r.tier.value == "digest" and not r.delivered]
        for r in quiet:
            print(f"  never shown (digest row): {r.tickers} {r.kind.value} {r.reason[:80]}")


async def day(
    setup: Callable[[World], None],
    start: datetime,
    end: datetime,
    *,
    enrich: bool = True,
    edgar: bool = False,
    lid_closed: tuple[datetime, datetime] | None = None,
) -> Out:
    clock = FakeClock(start)
    world = World(clock)
    setup(world)
    news: dict[str, Any] = {"enrichers": ["google_news"] if enrich else []}
    extra: dict[str, Any] = {}
    if edgar:
        news["primaries"] = ["edgar"]
        extra["sec_user_agent"] = "Test Runner test@example.org"
    cfg = engine_settings(providers={"news": news}, **extra)
    log = MemoryEventLog()
    eng = Engine.build(
        cfg,
        clock,
        InMemoryStore(),
        transport=world.transport,
        embedder=HashingEmbedder(),
        event_log=log,
        record=False,
    )
    assert eng.summary_service.primary is None, "these days run without a Claude key"
    await eng.start()
    if lid_closed is not None:
        await clock.run_until(lid_closed[0])
        clock.advance((lid_closed[1] - clock.now()).total_seconds(), sleep_gap=True)
    await clock.run_until(end)
    rows = await eng.store.alerts(limit=10_000)
    stories = await eng.store.stories(start - timedelta(days=5), limit=1000)
    await eng.stop()
    out = Out(rows=rows, stories=stories)
    for ev in await log.since(0) or []:
        if ev.type == "alert":
            out.pushes.append((ev.ts, Alert.model_validate(ev.payload)))
        elif ev.type == "alert_updated":
            out.updates.append((ev.ts, Alert.model_validate(ev.payload)))
        elif ev.type == "alert_deferred":
            out.deferred.append((ev.ts, Alert.model_validate(ev.payload)))
        elif ev.type == "digest":
            out.digests.append((ev.ts, ev.payload["items"]))
    print()
    out.show()
    return out


def majors(w: World, tk: str, at: datetime, *titles: str) -> None:
    """Up to three big newsrooms, a minute apart, in the feed and in Google News search."""
    for i, (src, title) in enumerate(zip(("Reuters", "Bloomberg", "CNBC"), titles, strict=False)):
        w.say(tk, at + timedelta(minutes=i), src, title)
        w.say(tk, at + timedelta(minutes=i), src, title, google=True)


# ================================================================== 1. normal good days
async def test_01_boring_day_is_silent() -> None:
    def setup(w: World) -> None:
        for tk, m in (("NVDA", 0.8), ("AAPL", -0.6), ("MSFT", 1.1), ("GOOGL", -1.4), ("AMZN", 0.3)):
            w.set_move(tk, et(*THU, 9, 30), m)

    out = await day(setup, uk(*THU, 9), uk(*THU, 21, 30))
    assert not out.pushes and not out.digests


async def test_02_listicle_and_roundup_spam_is_silent() -> None:
    def setup(w: World) -> None:
        spam = [
            ("NVDA", "Motley Fool", "Should You Buy Nvidia Stock Before the New Year?"),
            (
                "NVDA",
                "Zacks",
                "Nvidia (NVDA) Is a Trending Stock: Facts to Know Before Betting on It",
            ),
            ("AAPL", "Motley Fool", "3 Reasons to Buy Apple Stock Like There's No Tomorrow"),
            ("MSFT", "Zacks", "Microsoft (MSFT) Outpaces Stock Market Gains: What You Should Know"),
            ("GOOGL", "Motley Fool", "Prediction: Alphabet Will Be the First $10 Trillion Stock"),
            (
                "AMZN",
                "Benzinga",
                "If You Invested $1000 in Amazon 10 Years Ago, Here's What You'd Have",
            ),
            (
                "NVDA",
                "Benzinga",
                "Stock Market Today: Nasdaq Slips as Nvidia, Apple, Microsoft Fall",
            ),
            ("AAPL", "Seeking Alpha", "Apple: The Valuation No Longer Makes Sense"),
            ("NVDA", "Yahoo", "The Magnificent Seven Stocks Ranked for 2027"),
        ]
        for i, (tk, src, title) in enumerate(spam):
            w.say(tk, uk(*THU, 14, 35) + timedelta(minutes=5 * i), src, title)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 18))
    assert not out.pushes and not out.digests


async def test_03_analyst_downgrade_small_move_stays_quiet() -> None:
    def setup(w: World) -> None:
        w.say("AAPL", uk(*THU, 11), "CNBC", "Apple downgraded to underweight at Barclays")
        w.set_move("AAPL", et(*THU, 6, 5), -1.8)

    out = await day(setup, uk(*THU, 10, 30), uk(*THU, 16))
    assert not out.pushes


async def test_04_analyst_downgrade_with_big_fall_pushes_once() -> None:
    def setup(w: World) -> None:
        w.say("AAPL", uk(*THU, 14), "CNBC", "Apple downgraded to underweight at Barclays")
        w.set_move("AAPL", et(*THU, 9, 30), -4.4)

    out = await day(setup, uk(*THU, 13, 30), uk(*THU, 18))
    assert len(out.pushes) == 1 and "downgraded" in out.text()


async def test_05_slow_grind_to_4_5_no_news() -> None:
    def setup(w: World) -> None:
        for i in range(10):
            w.set_move("GOOGL", et(*THU, 9, 30) + timedelta(minutes=15 * i), -0.5 * i)

    out = await day(setup, uk(*THU, 14), uk(*THU, 18))
    assert len(out.pushes) == 1 and out.text() == "No clear news yet."
    assert out.pushes[0][1].direction and out.pushes[0][1].direction.value == "down"


async def test_06_one_minute_spike_is_ignored() -> None:
    def setup(w: World) -> None:
        w.path("NVDA", [(et(*THU, 10, 0, 20), 4.6), (et(*THU, 10, 1, 10), 0.4)])

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert not out.pushes


async def test_07_spike_and_full_reversal_two_alerts_at_most() -> None:
    def setup(w: World) -> None:
        w.path("NVDA", [(et(*THU, 10), 4.6), (et(*THU, 10, 20), 1.0), (et(*THU, 11, 30), -4.5)])

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 18))
    assert [a.direction.value for _, a in out.pushes if a.direction] == ["up", "down"]


# ================================================================== 2. earnings
MSFT_BEAT = (
    "Microsoft quarterly revenue beats estimates as Azure growth accelerates",
    "Microsoft earnings top forecasts on cloud strength",
    "Microsoft results beat Wall Street expectations, Azure up 38%",
)


async def test_08_earnings_beat_after_hours_waits_for_the_digest() -> None:
    def setup(w: World) -> None:
        majors(w, "MSFT", et(*WED, 16, 5), *MSFT_BEAT)
        w.path("MSFT", [(et(*WED, 16, 10), 6.1), (et(*THU, 9, 30), 6.0)])

    out = await day(setup, uk(*WED, 20, 30), uk(*THU, 18))
    assert not out.pushes  # 21:05 UK is outside work hours (D-25), and no repeat next day
    assert out.digests and out.digests[0][0] == uk(*THU, 9)
    top = out.digests[0][1][0]
    assert top["ticker"] == "MSFT" and top["move_pct"] > 0 and "beat" in top["headline"]


async def test_09_earnings_miss_after_hours_direction_and_reason() -> None:
    def setup(w: World) -> None:
        majors(
            w, "AMZN", et(*WED, 16, 2),
            "Amazon misses quarterly profit estimates as AWS growth slows",
            "Amazon earnings miss expectations, shares slide",
        )  # fmt: skip
        w.set_move("AMZN", et(*WED, 16, 6), -9.0)

    out = await day(setup, uk(*WED, 20, 30), uk(*THU, 12))
    top = out.digests[0][1][0]
    assert not out.pushes and top["ticker"] == "AMZN" and top["move_pct"] < -8
    assert "miss" in top["headline"].lower()


async def test_10_beat_but_stock_falls_shows_a_fall() -> None:
    def setup(w: World) -> None:
        majors(w, "MSFT", et(*WED, 16, 5), *MSFT_BEAT)
        w.set_move("MSFT", et(*WED, 16, 10), -5.0)

    out = await day(setup, uk(*WED, 20, 30), uk(*THU, 10))
    assert out.digests[0][1][0]["move_pct"] < 0


# ================================================================== 3. big confirmed news
async def test_11_ceo_exit_flat_price_pushes() -> None:
    def setup(w: World) -> None:
        majors(
            w, "AAPL", uk(*THU, 13),
            "Apple CEO Tim Cook to step down in January",
            "Tim Cook steps down as Apple CEO",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 15))
    assert len(out.pushes) == 1 and "Cook" in out.text()


@KNOWN_BAD("one ruling, two newsroom wordings: two stories, neither confirmed (lexical clustering)")
async def test_12_google_antitrust_ruling_early_move() -> None:
    def setup(w: World) -> None:
        majors(
            w, "GOOGL", uk(*THU, 15, 30),
            "Judge rules Google must share search data with rivals",
            "Google loses antitrust ruling over search monopoly",
        )  # fmt: skip
        w.set_move("GOOGL", uk(*THU, 15, 35), -2.4)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert len(out.pushes) == 1 and "Google" in out.text()
    assert out.pushes[0][0] <= uk(*THU, 15, 42)


async def test_13_azure_outage_with_fall_pushes_with_cause() -> None:
    def setup(w: World) -> None:
        w.say("MSFT", uk(*THU, 15), "Reuters", "Microsoft Azure outage hits airlines and banks")
        w.set_move("MSFT", uk(*THU, 15, 20), -4.2)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert len(out.pushes) == 1 and "outage" in out.text()


async def test_14_two_real_stories_same_hour_both_reach_danny() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 15),
            "Nvidia cuts quarterly revenue forecast",
            "Nvidia lowers its outlook on supply limits",
        )  # fmt: skip
        w.set_move("NVDA", uk(*THU, 15, 4), -2.5)
        majors(
            w, "NVDA", uk(*THU, 15, 30),
            "US bans Nvidia H30 chip sales to China",
            "Commerce Department bans exports of Nvidia chips to China",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    shown = out.text().lower()
    assert "forecast" in shown or "outlook" in shown
    assert "ban" in shown and len(out.pushes) == 2


async def test_15_premarket_export_ban_pushes_in_uk_morning() -> None:
    def setup(w: World) -> None:
        w.say("NVDA", uk(*THU, 10), "Reuters", "US bans Nvidia H30 chip sales to China")
        w.set_move("NVDA", uk(*THU, 10, 5), -5.2)

    out = await day(setup, uk(*THU, 9), uk(*THU, 12))
    assert len(out.pushes) == 1 and "bans" in out.text() and out.pushes[0][1].extended
    assert out.pushes[0][0] <= uk(*THU, 10, 15)


# ================================================================== 4. is the reason true?
@KNOWN_BAD("decide.attached_story takes the newest story of any type as the cause")
async def test_16_listicle_is_not_the_cause_of_a_fall() -> None:
    def setup(w: World) -> None:
        w.say("NVDA", uk(*THU, 15), "Motley Fool", "Should You Buy Nvidia Stock Before 2027?")
        w.set_move("NVDA", uk(*THU, 15, 20), -4.5)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert len(out.pushes) == 1
    assert "Should You Buy" not in out.text()


@KNOWN_BAD("a newer listicle replaces the real cause on the -4.6% row")
async def test_17_real_cause_beats_a_newer_listicle() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 15),
            "US bans Nvidia H30 chip sales to China",
            "Commerce Department bans exports of Nvidia chips to China",
        )  # fmt: skip
        w.say("NVDA", uk(*THU, 15, 10), "Motley Fool", "Is Nvidia Stock a Millionaire Maker?")
        w.set_move("NVDA", uk(*THU, 15, 15), -4.6)

    # changed after run 1: the -4.6% is deferred by the cooldown, so read that row too
    out = await day(setup, uk(*THU, 14, 30), uk(*FRI, 9, 30))
    assert len(out.pushes) == 1 and "ban" in out.text().lower()
    assert not any("Millionaire" in a.reason for _, a in out.deferred)


@KNOWN_BAD("gates: the first attached story blocks the real cause for good")
async def test_18_listicle_does_not_block_the_late_real_cause() -> None:
    def setup(w: World) -> None:
        w.set_move("AMZN", uk(*THU, 15, 10), -4.5)
        w.say("AMZN", uk(*THU, 15, 18), "Zacks", "Amazon (AMZN) Stock: What Investors Should Know")
        w.say("AMZN", uk(*THU, 15, 30), "Reuters", "Amazon hit by $5 billion FTC antitrust fine")

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert "FTC" in out.text()


@KNOWN_BAD("a routine Form 4 becomes the cause of a fall")
async def test_19_routine_form4_is_not_the_cause() -> None:
    def setup(w: World) -> None:
        w.filings.append(Filing("NVDA", uk(*THU, 15), "4"))
        w.set_move("NVDA", uk(*THU, 15, 20), -4.5)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17), edgar=True)
    assert len(out.pushes) == 1 and "insider" not in out.text()


@KNOWN_BAD("any headline in the last hour is presented as the cause")
async def test_20_good_news_is_not_the_cause_of_a_fall() -> None:
    def setup(w: World) -> None:
        w.say("NVDA", uk(*THU, 15), "TechCrunch", "Nvidia launches new AI model for robots")
        w.set_move("NVDA", uk(*THU, 15, 20), -4.8)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    # council G2: the story stays attached and may be shown as "Latest headline" [O-80]
    assert len(out.pushes) == 1
    [a] = out.screen().values()
    assert a.cause == "none" and a.reason.startswith("No clear cause")


@KNOWN_BAD("composer shows the day move (+1.2%), not the -2.1% reaction that caused the push")
async def test_21_early_move_shows_the_direction_of_the_reaction() -> None:
    def setup(w: World) -> None:
        w.set_move("NVDA", et(*THU, 9, 30), 3.4)
        # changed after run 1: one newsroom, so the push comes from the fall, not the headline
        w.say("NVDA", uk(*THU, 15, 30), "Reuters", "US bans Nvidia H30 chip sales to China")
        w.set_move("NVDA", uk(*THU, 15, 34), 1.2)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert len(out.pushes) == 1
    a = out.pushes[0][1]
    assert a.move_since_news_pct is not None and a.move_since_news_pct < -2
    line = AlertComposer.message(a)
    # today: "NVDA +1.2% ...: US bans Nvidia H30 chip sales to China", direction "up"
    assert "-2.1%" in line, line


# ================================================================== 5. false alarms
@KNOWN_BAD("classify: a bare 'warns' is GUIDANCE, a critical type")
async def test_22_microsoft_warns_of_hackers_is_not_a_profit_warning() -> None:
    def setup(w: World) -> None:
        majors(
            w, "MSFT", uk(*THU, 13),
            "Microsoft warns of Russian hackers targeting diplomats",
            "Microsoft warns customers about new phishing campaign",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes


@KNOWN_BAD("enrichment counts unrelated articles as confirmation")
async def test_23_enrichment_does_not_confirm_with_unrelated_articles() -> None:
    def setup(w: World) -> None:
        w.say("MSFT", uk(*THU, 13), "Yahoo", "Microsoft warns Windows 10 users to upgrade")
        for src, title in (
            ("Reuters", "Microsoft signs lease for new London office"),
            ("CNBC", "Microsoft Outlook gets a redesign"),
        ):
            w.say("MSFT", uk(*THU, 12, 55), src, title, google=True)

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes


@KNOWN_BAD("classify never checks whose guidance it is")
async def test_24_another_companys_guidance_is_not_nvidias() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 13),
            "Nvidia-backed CoreWeave cuts full-year forecast",  # reworded after run 1
            "CoreWeave, backed by Nvidia, lowers its outlook",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes


@KNOWN_BAD("classify: 'buy X Nvidia chips' is a takeover of Nvidia")
async def test_25_buying_nvidia_chips_is_not_a_takeover_of_nvidia() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 13),
            "Microsoft to buy $10 billion of Nvidia chips",
            "Microsoft to purchase Nvidia chips worth $10 billion",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not any(s.event_type.value == "takeover_target" for s in out.stories)
    assert not out.pushes


@KNOWN_BAD("classify has no notion of a denial (debatable: the text shown is true)")
async def test_26_denial_does_not_push_as_the_event() -> None:
    def setup(w: World) -> None:
        majors(
            w, "AAPL", uk(*THU, 13),
            "Apple denies report that CEO Tim Cook is stepping down",
            "Apple says CEO Tim Cook is not leaving, denies report",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes


async def test_27_single_source_takeover_rumour_does_not_push() -> None:
    def setup(w: World) -> None:
        w.say("AAPL", uk(*THU, 13), "Benzinga", "Apple reportedly in talks to acquire Perplexity")

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes


async def test_28_amazon_rainforest_is_not_amazon() -> None:
    def setup(w: World) -> None:
        majors(
            w, "AMZN", uk(*THU, 13),
            "Brazil bans logging in Amazon rainforest reserve",
            "Brazil government bans gold mining in the Amazon rainforest",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes and not out.digests


@KNOWN_BAD("classify: 'CEO leaves Beijing' is a CEO exit")
async def test_29_ceo_travel_is_not_a_ceo_exit() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 13),
            "Nvidia CEO Jensen Huang leaves Beijing after trade talks",
            "Nvidia CEO Huang departs China without chip deal",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes


# ================================================================== 6. the whole market
async def test_30_sudden_selloff_is_one_alert() -> None:
    def setup(w: World) -> None:
        for i, (tk, m) in enumerate(
            (("NVDA", -5.1), ("AAPL", -4.2), ("MSFT", -4.1), ("GOOGL", -4.4), ("AMZN", -4.6))
        ):
            w.set_move(tk, uk(*THU, 15, 30 + i), m)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 18))
    assert len(out.pushes) == 1 and "Market-wide" in out.text()


async def test_31_selloff_over_an_hour_is_not_five_alerts() -> None:
    def setup(w: World) -> None:
        for i, tk in enumerate(("NVDA", "AMZN", "GOOGL", "AAPL", "MSFT")):
            w.path(
                tk, [(uk(*THU, 15, 0), -2.0), (uk(*THU, 15, 15) + timedelta(minutes=13 * i), -4.3)]
            )

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 18))
    assert len(out.pushes) <= 2


async def test_32_fed_day_evening_goes_to_the_digest() -> None:
    def setup(w: World) -> None:
        for tk in ("NVDA", "AAPL", "MSFT", "GOOGL", "AMZN"):
            w.path(tk, [(et(*WED, 14, 5), -4.4), (et(*WED, 15, 50), -4.2)])

    out = await day(setup, uk(*WED, 14, 30), uk(*THU, 9, 30))
    assert not out.pushes and len(out.digests) == 1 and len(out.digests[0][1]) == 1


@KNOWN_BAD("digest rows made in work hours never trigger a digest")
async def test_33_company_news_during_a_selloff_is_still_shown() -> None:
    def setup(w: World) -> None:
        for tk in ("NVDA", "MSFT", "GOOGL", "AMZN"):
            w.set_move(tk, uk(*THU, 15), -4.3)
        majors(
            w, "NVDA", uk(*THU, 15, 40),
            "Nvidia hit with $8 billion EU antitrust fine",
            "European Commission fines Nvidia $8 billion",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 14, 30), uk(*FRI, 9, 30))
    assert "fine" in (out.text() + out.digest_text()).lower()


# ================================================================== 7. calendar and laptop
async def test_34_weekend_news_is_in_the_monday_digest() -> None:
    def setup(w: World) -> None:
        majors(
            w, "GOOGL", uk(2026, 12, 19, 14),
            "Judge rules Google must sell its ad exchange",
            "Google loses antitrust ruling over ad business",
        )  # fmt: skip

    out = await day(setup, uk(*FRI, 17), uk(2026, 12, 21, 9, 30))
    assert "Google" in (out.text() + out.digest_text())


async def test_35_weekend_ceo_exit_is_not_lost() -> None:
    def setup(w: World) -> None:
        majors(
            w, "AAPL", uk(2026, 12, 19, 14),
            "Apple CEO Tim Cook to step down in January",
            "Tim Cook steps down as Apple CEO",
        )  # fmt: skip

    out = await day(setup, uk(*FRI, 17), uk(2026, 12, 21, 12))
    assert "Cook" in (out.text() + out.digest_text())


async def test_36_us_holiday_critical_news_still_reaches_danny() -> None:
    thanksgiving = (2026, 11, 26)

    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*thanksgiving, 11),
            "China bans Nvidia chips from data centres",
            "China government bans Nvidia chips in state projects",  # reworded after run 1
        )  # fmt: skip

    out = await day(setup, uk(2026, 11, 25, 17), uk(*thanksgiving, 17))
    assert len(out.pushes) == 1


async def test_37_half_day_no_ghost_alerts() -> None:
    half = (2026, 11, 27)

    def setup(w: World) -> None:
        w.path("AMZN", [(et(*half, 9, 30), 1.0), (et(*half, 12, 0), 2.0)])

    out = await day(setup, uk(*half, 9), uk(*half, 22))
    assert not out.pushes


async def test_38_laptop_asleep_over_the_open() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 14, 35),
            "US bans Nvidia H30 chip sales to China",
            "Commerce Department bans exports of Nvidia chips to China",
        )  # fmt: skip
        w.path("NVDA", [(uk(*THU, 14, 40), -6.0), (uk(*THU, 15, 30), -5.5)])

    out = await day(setup, uk(*THU, 9), uk(*THU, 18), lid_closed=(uk(*THU, 14, 0), uk(*THU, 16, 0)))
    shown = out.text() + out.digest_text()
    assert "Nvidia" in shown and len(out.pushes) <= 1


async def test_39_us_clocks_change_first(  # 14 to 28 March 2027: the US open is 13:30 UK
) -> None:
    d = (2027, 3, 16)

    def setup(w: World) -> None:
        w.set_move("NVDA", et(*d, 9, 31), -4.5)

    out = await day(setup, uk(*d, 9), uk(*d, 17))
    assert len(out.pushes) == 1
    assert uk(*d, 13, 31) <= out.pushes[0][0] <= uk(*d, 13, 37)


# ================================================================== 8. odd feeds
async def test_40_old_article_resurfacing_is_not_the_cause() -> None:
    def setup(w: World) -> None:
        w.say(
            "NVDA", uk(2026, 12, 15, 12), "Reuters", "US bans Nvidia H30 chip sales to China",
            appears=uk(*THU, 15),
        )  # fmt: skip
        w.set_move("NVDA", uk(*THU, 15, 5), -4.4)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert len(out.pushes) == 1 and "bans" not in out.text()


@KNOWN_BAD("news poller drops items indexed more than 30 min late")
async def test_41_feed_40_minutes_late_is_still_read() -> None:
    def setup(w: World) -> None:
        for src, title in (
            ("Reuters", "US bans Nvidia H30 chip sales to China"),
            ("Bloomberg", "Commerce Department bans exports of Nvidia chips to China"),
        ):
            w.say("NVDA", uk(*THU, 14), src, title, appears=uk(*THU, 14, 40))

    out = await day(setup, uk(*THU, 12), uk(*THU, 17))
    assert "Nvidia" in out.text()


async def test_42_dividend_is_quiet() -> None:
    def setup(w: World) -> None:
        w.say("MSFT", uk(*THU, 15), "Reuters", "Microsoft declares quarterly dividend of $0.91")
        w.set_move("MSFT", et(*THU, 9, 30), -0.7)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 18))
    assert not out.pushes


@KNOWN_BAD("split guard passes as soon as any story is attached")
async def test_43_split_day_is_not_a_crash() -> None:
    def setup(w: World) -> None:
        w.set_move("NVDA", et(*THU, 4), -75.0)  # 4-for-1, the provider's close is unadjusted
        w.say("NVDA", uk(*THU, 9, 30), "CNBC", "Nvidia 4-for-1 stock split takes effect today")

    out = await day(setup, uk(*THU, 8, 30), uk(*THU, 16))
    assert not out.pushes


@KNOWN_BAD("not planned yet (council A10): Story.corrected is set but nothing reads it")
async def test_44_retraction_reaches_danny() -> None:
    def setup(w: World) -> None:
        majors(
            w, "AAPL", uk(*THU, 13),
            "Apple CEO Tim Cook to step down in January",
            "Tim Cook steps down as Apple CEO",
        )  # fmt: skip
        w.say(
            "AAPL",
            uk(*THU, 13, 40),
            "Reuters",
            "CORRECTED: Apple CEO Tim Cook is not stepping down",
        )

    out = await day(setup, uk(*THU, 12), uk(*FRI, 9, 30))
    assert "not stepping down" in out.text() + out.digest_text()


@KNOWN_BAD("8-K reason is an item code")
async def test_45_8k_reason_is_readable() -> None:
    def setup(w: World) -> None:
        w.filings.append(
            Filing("NVDA", uk(*THU, 15), "8-K", (("5.02", "Departure of Directors or Officers"),))
        )
        w.set_move("NVDA", uk(*THU, 15, 10), -4.5)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17), edgar=True)
    assert len(out.pushes) == 1
    assert "(5.02)" not in out.text()


@KNOWN_BAD("digest rows made in work hours never trigger a digest")
async def test_46_work_hours_news_is_visible_the_same_or_next_day() -> None:
    def setup(w: World) -> None:
        majors(
            w, "GOOGL", uk(*THU, 13),
            "Judge rules Google must share search data with rivals",
            "Google loses antitrust ruling over search monopoly",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*FRI, 9, 30))
    assert "Google" in out.text() + out.digest_text()


# ================================================================== 9. added after run 1
# (from the classifier corpus and HANDOFF 'Alert-quality follow-ups')
@KNOWN_BAD("classify misses 'cuts revenue forecast' and 'lowers sales outlook'")
async def test_47_common_guidance_wording_is_recognised() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 15),
            "Nvidia cuts revenue forecast on China curbs",
            "Nvidia lowers sales outlook",
        )  # fmt: skip
        w.set_move("NVDA", uk(*THU, 15, 5), -3.0)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert len(out.pushes) == 1


@KNOWN_BAD("classify misses government action without ban/sanction words")
async def test_48_government_action_without_the_word_ban() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 15),
            "China tells companies to stop buying Nvidia chips",
            "Beijing orders tech firms to halt Nvidia chip purchases",
        )  # fmt: skip
        w.set_move("NVDA", uk(*THU, 15, 5), -3.0)

    out = await day(setup, uk(*THU, 14, 30), uk(*THU, 17))
    assert len(out.pushes) == 1


@KNOWN_BAD("classify: 'Berkshire buys Apple shares' is a takeover of Apple")
async def test_49_buffett_buying_shares_is_not_a_takeover() -> None:
    def setup(w: World) -> None:
        majors(
            w, "AAPL", uk(*THU, 13),
            "Berkshire Hathaway buys Apple shares again",
            "Buffett's Berkshire buys more Apple stock",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert not out.pushes


@KNOWN_BAD("gates: an existing market-wide group swallows critical company news")
async def test_50_critical_news_during_a_selloff_is_shown() -> None:
    def setup(w: World) -> None:
        for tk in ("NVDA", "MSFT", "GOOGL", "AAPL"):
            w.set_move(tk, uk(*THU, 15), -4.3)
        majors(
            w, "AAPL", uk(*THU, 15, 40),
            "Apple CEO Tim Cook to step down in January",
            "Tim Cook steps down as Apple CEO",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 14, 30), uk(*FRI, 9, 30))
    assert "Cook" in out.text() + out.digest_text()


@KNOWN_BAD("one event becomes one digest line per newsroom (lexical clustering)")
async def test_51_one_event_is_one_digest_line() -> None:
    def setup(w: World) -> None:
        majors(
            w, "GOOGL", uk(*THU, 18, 30),
            "Judge rules Google must share search data with rivals",
            "Google loses antitrust ruling over search monopoly",
            "Google ordered by court to open up search data",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 17), uk(*FRI, 9, 30))
    assert len(out.digests) == 1 and len(out.digests[0][1]) == 1


@KNOWN_BAD("classify needs the word CEO; 'Jensen Huang resigns' is OTHER")
async def test_52_ceo_exit_without_the_word_ceo() -> None:
    def setup(w: World) -> None:
        majors(
            w, "NVDA", uk(*THU, 13),
            "Jensen Huang to leave Nvidia after three decades",
            "Nvidia's Jensen Huang resigns",
        )  # fmt: skip

    out = await day(setup, uk(*THU, 12), uk(*FRI, 9, 30))
    assert len(out.pushes) == 1


@KNOWN_BAD("alerts demoted by the cap or cooldown never trigger a digest")
async def test_53_alerts_over_the_cap_are_in_the_next_digest() -> None:
    def setup(w: World) -> None:
        for i, tk in enumerate(("NVDA", "AMZN", "GOOGL", "AAPL")):
            w.path(
                tk, [(uk(*THU, 15, 0), -2.0), (uk(*THU, 15, 15) + timedelta(minutes=13 * i), -4.3)]
            )

    # D-25 keeps the 2-per-hour cap; the ones over it must then be in the digest
    out = await day(setup, uk(*THU, 14, 30), uk(*FRI, 9, 30))
    assert len(out.pushes) == 2 and len(out.deferred) == 2
    assert {i["ticker"] for _, d in out.digests for i in d} >= {"GOOGL", "AAPL"}


@KNOWN_BAD("an unrelated search result confirms the story and becomes the reason")
async def test_54_reason_is_not_an_unrelated_search_result() -> None:
    def setup(w: World) -> None:
        w.say(
            "NVDA", uk(*THU, 13), "Reuters", "US bans Nvidia H30 chip sales to China",
            appears=uk(*THU, 13, 5),
        )  # fmt: skip
        w.say(
            "NVDA", uk(*THU, 13, 3), "CNBC", "Nvidia opens research centre in Vietnam", google=True
        )

    out = await day(setup, uk(*THU, 12), uk(*THU, 16))
    assert "Vietnam" not in out.text()
