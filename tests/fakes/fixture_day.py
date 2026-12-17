"""The P8a fixture day: a small synthetic trading day for the end-to-end test (BUILD_PLAN P8a).

Wednesday 16 Dec 2026 09:25 ET (14:25 UK) to Thursday 17 Dec 04:15 ET (09:15 UK), five tickers:

| when (ET)      | what                                                     | expected           |
|----------------|----------------------------------------------------------|--------------------|
| 09:45          | NVDA preliminary revenue miss: Reuters, Bloomberg, CNBC  | heavy story        |
| 09:48 to 09:50 | NVDA falls 2.5% after the news (move_day -2.2%)          | ``early_move``     |
| 10:15          | AAPL "could double" explainer (noise)                    | nothing (ambient)  |
| 11:00          | AMZN -4.5%, no news                                      | ``price_only``     |
| 11:20          | AMZN AWS outage, Reuters + Bloomberg                     | the same alert,    |
|                |                                                          | updated with cause |
| 12:15          | AAPL -4.3%, GOOGL -3.4%, MSFT -3.3% together             | one ``market_wide``|
| 13:30          | GOOGL Pixel features (noise)                             | nothing            |
| 16:30 / 16:35  | MSFT earnings beat (3 newsrooms), +5% after hours        | ``alert_deferred`` |
| 04:00 (day 2)  | 09:00 UK: digest with MSFT earnings on top; MSFT +6%     | digest, no         |
|                | pre-market against the 16 Dec close                     | interrupt          |

The recordings in ``tests/fixtures/recorded/fixture-day/`` were made by running the engine
live against :class:`FakeMarket` with this script (``scripts/gen_fixture_day.py``); the test
replays them through ``ReplayTransport`` and the real adapters.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from newsengine.bus.log import EventLog, MemoryEventLog
from newsengine.clock import FakeClock
from newsengine.cluster.embedder import HashingEmbedder
from newsengine.config import Settings
from newsengine.engine.pipeline import Engine
from newsengine.models import Alert, BusEvent, Digest
from newsengine.recording.replay import ReplayTransport, load_lines
from newsengine.store.base import Store
from newsengine.store.memory import InMemoryStore
from newsengine.summarise import FakeSummariser
from tests.conftest import REPO_ROOT
from tests.fakes.market import FakeMarket, FakeNews, engine_settings, et

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "recorded" / "fixture-day"
START = et(2026, 12, 16, 9, 25)
END = et(2026, 12, 17, 4, 15)

NVDA_SNIPPET = (
    "Nvidia said preliminary fourth-quarter revenue would come in below analyst estimates, "
    "citing slower data center shipments."
)
AMZN_SNIPPET = (
    "An outage at Amazon Web Services knocked several major websites and apps offline on "
    "Wednesday, the company said on its status page."
)
MSFT_SNIPPET = (
    "Microsoft reported quarterly revenue above Wall Street estimates as growth at its Azure "
    "cloud unit accelerated, sending shares higher in extended trading."
)


def market(clock: FakeClock) -> FakeMarket:
    m = FakeMarket(clock)
    d1 = (2026, 12, 16)
    m.path("NVDA", [(et(*d1, 9, 0), 0.3), (et(*d1, 9, 48), -1.0), (et(*d1, 9, 50), -2.2)])
    m.path("NVDA", [(et(*d1, 10, 40), -1.5), (et(*d1, 12, 30), -0.8)])
    m.path("AAPL", [(et(*d1, 9, 0), 0.2), (et(*d1, 12, 15), -4.3), (et(*d1, 12, 45), -1.0)])
    m.path("GOOGL", [(et(*d1, 9, 0), -0.1), (et(*d1, 12, 15), -3.4), (et(*d1, 12, 45), -0.8)])
    m.path("MSFT", [(et(*d1, 9, 0), 0.1), (et(*d1, 12, 15), -3.3), (et(*d1, 12, 45), -0.5)])
    m.path("MSFT", [(et(*d1, 16, 35), 5.0)])
    # day 2: +6% against the 16 Dec close (-0.5% from base)
    m.path("MSFT", [(et(2026, 12, 17, 4, 0), round((0.995 * 1.06 - 1) * 100, 4))])
    m.path("AMZN", [(et(*d1, 9, 0), 0.4), (et(*d1, 11, 0), -4.5), (et(*d1, 11, 45), -1.0)])
    # three newsrooms, three different headlines: the singleton EARNINGS type rule merges
    # them (copies would count as one outlet), so the stories are heavy
    nvda = (
        ("Reuters", "reuters.com", "Nvidia preliminary quarterly revenue misses estimates"),
        ("Bloomberg", "bloomberg.com", "Nvidia says quarterly revenue came in below estimates"),
        ("CNBC", "cnbc.com", "Nvidia preliminary earnings miss analyst estimates"),
    )
    for src, host, title in nvda:
        m.add_news(
            FakeNews(
                "NVDA",
                et(*d1, 9, 45),
                title,
                f"https://www.{host}/technology/nvidia-preliminary-results-2026-12-16/",
                src,
                NVDA_SNIPPET,
            )
        )
    msft = (
        (
            "Reuters",
            "reuters.com",
            "Microsoft quarterly revenue beats estimates as Azure growth accelerates",
        ),
        ("Bloomberg", "bloomberg.com", "Microsoft earnings top forecasts on cloud strength"),
        ("CNBC", "cnbc.com", "Microsoft results beat Wall Street expectations, Azure up 38%"),
    )
    for src, host, title in msft:
        m.add_news(
            FakeNews(
                "MSFT",
                et(*d1, 16, 30),
                title,
                f"https://www.{host}/technology/microsoft-results-2026-12-16/",
                src,
                MSFT_SNIPPET,
            )
        )
    for src, host in (("Reuters", "reuters.com"), ("Bloomberg", "bloomberg.com")):
        m.add_news(
            FakeNews(
                "AMZN",
                et(*d1, 11, 20),
                "Amazon Web Services outage disrupts major websites",
                f"https://www.{host}/technology/aws-outage-2026-12-16/",
                src,
                AMZN_SNIPPET,
            )
        )
    m.add_news(
        FakeNews(
            "AAPL",
            et(*d1, 10, 15),
            "Why Apple stock could double, according to one analyst",
            "https://www.fool.com/investing/2026/12/16/why-apple-stock-could-double/",
            "Motley Fool",
            "One analyst sees a path for Apple shares to double over five years.",
        )
    )
    m.add_news(
        FakeNews(
            "GOOGL",
            et(*d1, 13, 30),
            "Alphabet unveils new Pixel features",
            "https://www.theverge.com/2026/12/16/google-pixel-feature-drop/",
            "The Verge",
            "Google is rolling out new features to Pixel phones.",
        )
    )
    return m


def settings(**overrides: Any) -> Settings:
    return engine_settings(**overrides)


def build_engine(
    clock: FakeClock,
    transport: httpx.AsyncBaseTransport,
    *,
    store: Store | None = None,
    event_log: EventLog | None = None,
    summariser: FakeSummariser | None = None,
    cfg: Settings | None = None,
    record: bool = False,
) -> Engine:
    return Engine.build(
        cfg or settings(),
        clock,
        store or InMemoryStore(),
        transport=transport,
        summariser=summariser or FakeSummariser(clock=clock),
        embedder=HashingEmbedder(),
        event_log=event_log or MemoryEventLog(),
        record=record,
    )


@dataclass
class DayRun:
    events: list[BusEvent]
    alerts: list[Alert]
    digests: list[Digest]
    engine: Engine
    misses: int


async def replay_day(until: Any = END) -> DayRun:
    """Replay the recorded fixture day through the real adapters (``ReplayTransport``)."""
    clock = FakeClock(START)
    transport = ReplayTransport(load_lines(FIXTURE_DIR), clock)
    log_ = MemoryEventLog()
    eng = build_engine(clock, transport, event_log=log_)
    await eng.start()
    await clock.run_until(until)
    await eng.stop()
    events = await log_.since(0) or []
    digests = [Digest.model_validate(e.payload) for e in events if e.type == "digest"]
    return DayRun(events, await eng.store.alerts(limit=10_000), digests, eng, transport.misses)


_CACHED: DayRun | None = None


async def cached_day() -> DayRun:
    """One replay shared by the tests that only read its results (data only: the engine is
    stopped, and the in-memory store has no loop-bound state)."""
    global _CACHED
    if _CACHED is None:
        _CACHED = await replay_day()
    return _CACHED
