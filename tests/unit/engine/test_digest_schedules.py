"""Durable poller reproductions for O-64, including work start and offline restart."""

from datetime import UTC, datetime
from itertools import permutations

import httpx
import pytest

from newsengine.api.app import create_app
from newsengine.clock import FakeClock
from newsengine.feed.render import render
from newsengine.models import NewsItem
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import bus_events
from tests.unit.engine.test_group_parity import DAY, poll_group
from tests.unit.engine.test_publication import durable, settings

ACTIVE = "Microsoft to acquire Nvidia"
PASSIVE = "Nvidia agrees to be acquired by Microsoft"
THIRD = "Nvidia to be bought by Microsoft"
EPS = "Nvidia Q3 earnings: EPS $0.62"
REVENUE = "Nvidia Q3 earnings: revenue $35 billion"
UNDATED_REVENUE = "Nvidia quarterly earnings: revenue $35 billion"
Q2 = ("Nvidia Q2 earnings: EPS $0.50", "Nvidia Q2 earnings: revenue $32 billion")


def utc(hour, minute):
    return datetime(*DAY, hour, minute, tzinfo=UTC)


async def ingest(engine, clock, title, outlet, published=None, ticker="NVDA"):
    item = NewsItem(
        provider="massive_news",
        url=f"https://{outlet}.com/{clock.now().strftime('%H%M')}",
        headline=title,
        published_at=published or clock.now(),
        first_seen_at=clock.now(),
        tickers=(ticker,),
    )
    [article] = await engine.news_poller.ingest([item])
    await engine.on_news([article])


async def pushes(engine):
    return [
        (e.ts, e.payload["kind"], e.payload["sources"][0]["headline"], e.payload["corroboration"])
        for e in await bus_events(engine, "alert")
    ]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "titles",
    [*permutations((EPS, REVENUE, Q2[0])), *permutations((EPS, REVENUE, *Q2))],
)
async def test_pair_each_quarter_in_one_list(tmp_path, titles, restart):
    clock = FakeClock(utc(8, 40))
    fake = FakeMongo()
    cfg = settings(("NVDA",), 4)
    path = tmp_path / "db"
    by_quarter = {"Q2": set(), "Q3": set()}

    async def check(engine):
        preview = await engine.digest_builder.preview(None, clock.now())
        wake = await engine.build_digest("wake")
        assert not await pushes(engine)
        stored = await engine.store.latest_digest()
        assert len(stored.items) == len(titles)
        moves = {item.url: item.move_pct for item in stored.items}
        for digest in (preview, wake):
            assert len(digest.items) == 2
            for item in digest.items:
                quarter = item.headline.split()[1]
                urls = getattr(item, "urls", (item.url,))
                assert set(urls) == by_quarter[quarter]
                assert getattr(item, "moves_pct", (item.move_pct,)) == tuple(moves[u] for u in urls)
                assert set(item.headline.split(" / ")) == {t for t in titles if quarter in t}
            assert {i.headline.split()[1] for i in digest.items} == set(by_quarter)

    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        for i, title in enumerate(titles):
            outlet = ("reuters", "bloomberg", "wsj", "cnbc")[i]
            by_quarter[title.split()[1]].add(f"https://{outlet}.com/084{1 + i}")
            await ingest(engine, clock, title, outlet, utc(8, 41))
            await poll_group(engine, clock, {"NVDA": 100}, 1)
        if not restart:
            await check(engine)
    if restart:
        async with durable(path, fake, clock, cfg, sql_log=True) as engine:
            await check(engine)


MORNING = {
    865721: ((ACTIVE, "local", 102.5, 1), (PASSIVE, "reuters", 92.5, 2)),
    865408: ((PASSIVE, "wsj", 92.5, 2), (ACTIVE, "wsj", 102.5, 3)),
    5790756: ((ACTIVE, "wsj", 107.5, 1), (PASSIVE, "reuters", 97.5, 2)),
}


@pytest.mark.parametrize(
    "seed,restart", [(865721, True), (865408, False), (5790756, False), (5790756, True)]
)
async def test_wakes_keep_ordinary_pushes(tmp_path, seed, restart):
    clock = FakeClock(utc(8, 55))
    fake = FakeMongo()
    path = tmp_path / "outbox"
    cfg = settings(trigger=4)

    async def finish(engine):
        if seed == 5790756:
            await ingest(engine, clock, THIRD, "bloomberg", utc(8, 56))
        await poll_group(engine, clock, {"NVDA": 107.5}, 7 if seed == 5790756 else 5)
        return await pushes(engine)

    async with durable(path, fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        for i, (title, outlet, price, minutes) in enumerate(MORNING[seed]):
            await ingest(engine, clock, title, outlet, utc(8, 56))
            await poll_group(engine, clock, {"NVDA": price}, minutes)
            if i or seed != 5790756:
                await engine.digest_if_due(clock.now(), woke=True)
        if not restart:
            events = await finish(engine)
    if restart:
        async with durable(path, fake, clock, cfg, sql_log=True) as engine:
            events = await finish(engine)
    if seed == 865408:
        assert events == []
    else:
        title = PASSIVE if seed == 865721 else ACTIVE
        assert events == [(utc(9, 2), "news_and_move", title, "single_source")]


async def test_work_start_shows_second_deal_report(tmp_path):
    clock = FakeClock(utc(8, 55))
    async with durable(
        tmp_path / "db", FakeMongo(), clock, settings(trigger=4), sql_log=True
    ) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        await ingest(engine, clock, PASSIVE, "bloomberg", clock.now())
        await poll_group(engine, clock, {"NVDA": 102.5}, 1)
        first = await engine.digest_if_due(clock.now(), woke=True)
        await ingest(engine, clock, ACTIVE, "bloomberg", utc(8, 56))
        await poll_group(engine, clock, {"NVDA": 100}, 3)
        second = await engine.digest_if_due(clock.now())
        await poll_group(engine, clock, {"NVDA": 100}, 3)
        [a], [b] = first.items, second.items
        assert (a.headline, b.headline) == (PASSIVE, ACTIVE)
        assert a.story_id != b.story_id
        assert (a.url, b.url) == ("https://bloomberg.com/0856", "https://bloomberg.com/0857")


async def test_pushed_deal_does_not_suppress_unseen_report(tmp_path):
    clock = FakeClock(utc(15, 0))
    async with durable(
        tmp_path / "db", FakeMongo(), clock, settings(trigger=4), sql_log=True
    ) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        await ingest(engine, clock, ACTIVE, "reuters")
        await poll_group(engine, clock, {"NVDA": 107.5}, 2)
        await engine.digest_if_due(clock.now(), woke=True)
        await ingest(engine, clock, PASSIVE, "bloomberg")
        for price in (100, 104.5):
            await poll_group(engine, clock, {"NVDA": price}, 3)
            await engine.digest_if_due(clock.now(), woke=True)
        clock.advance((utc(18, 4) - clock.now()).total_seconds())
        await poll_group(engine, clock, {"AAPL": 100}, 1)
        await poll_group(engine, clock, {"AAPL": 104.5}, 5)
        wake = await engine.digest_if_due(clock.now(), woke=True)
        assert await pushes(engine) == [(utc(15, 2), "news_and_move", ACTIVE, "single_source")]
        assert sorted(i.ticker for i in wake.items) == ["AAPL", "NVDA"]
        [peer] = [i for i in wake.items if i.ticker == "NVDA"]
        assert (peer.headline, peer.url) == (PASSIVE, "https://bloomberg.com/1503")
        assert peer.move_pct == pytest.approx(4.5)


@pytest.mark.parametrize("price", [97, 103])
async def test_capped_deal_step_stays_visible(tmp_path, price):
    clock = FakeClock(utc(15, 0))
    async with durable(
        tmp_path / "db", FakeMongo(), clock, settings(trigger=4), sql_log=True
    ) as engine:
        flat = dict.fromkeys(engine.symbols, 100)
        await poll_group(engine, clock, flat, 1)
        await ingest(engine, clock, "Nvidia agrees to be acquired by Consortium", "cnbc")
        await poll_group(engine, clock, flat, 1)
        await poll_group(engine, clock, {**flat, "NVDA": price}, 2)
        await ingest(engine, clock, "Consortium to buy Nvidia", "reuters")
        await poll_group(engine, clock, {**flat, "NVDA": 104.5}, 3)
        wake = await engine.build_digest("wake")
        assert [row[1] for row in await pushes(engine)] == ["early_move"]
        [deal] = [i for i in wake.items if i.tier == "digest_priority"]
        assert (deal.headline, deal.url) == ("Consortium to buy Nvidia", "https://reuters.com/1504")
        assert deal.move_pct == pytest.approx(4.5)


@pytest.mark.parametrize("wake", [True, False])
async def test_earnings_after_revenue_report(tmp_path, wake):
    clock = FakeClock(utc(17, 20))
    cfg = settings(("AMZN",), 4)
    async with durable(tmp_path / "db", FakeMongo(), clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"AMZN": 100}, 1)
        revenue = "Amazon Q3 revenue $35.1bn"
        eps = "Amazon Q3 EPS $0.81"
        await ingest(engine, clock, revenue, "reuters", ticker="AMZN")
        if wake:
            [item] = (await engine.build_digest("wake")).items
            assert item.headline == revenue
        clock.advance(60)
        await ingest(engine, clock, eps, "bloomberg", ticker="AMZN")
        await poll_group(engine, clock, {"AMZN": 104.5}, 3)
        assert await pushes(engine) == [
            (utc(17, 23), "news_and_move", title, "single_source")
            for title in ([eps] if wake else [eps, revenue])
        ]


async def test_earnings_pushes_stay_independent(tmp_path):
    clock = FakeClock(utc(15, 0))
    async with durable(
        tmp_path / "db", FakeMongo(), clock, settings(trigger=4), sql_log=True
    ) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        await ingest(engine, clock, EPS, "reuters")
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        await ingest(engine, clock, REVENUE, "bloomberg")
        await poll_group(engine, clock, {"NVDA": 104.5}, 5)
        assert await pushes(engine) == [
            (utc(15, 3), "news_and_move", title, "single_source") for title in (REVENUE, EPS)
        ]


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("restart", [False, True])
async def test_earnings_consume_both_slots_before_market_group(tmp_path, sign, restart):
    clock = FakeClock(utc(16, 12))
    fake = FakeMongo()
    cfg = settings(("MSFT", "AAPL", "NVDA", "GOOGL", "AMZN"), 4)
    revenue = "Microsoft Q3 revenue $35.1bn"
    eps = "Microsoft Q3 EPS $0.81"
    flat = dict.fromkeys(cfg.symbols, 100)
    price = 100 + sign * 4.5

    async def finish(engine):
        await ingest(engine, clock, eps, "bloomberg", ticker="MSFT")
        await poll_group(engine, clock, {**flat, "MSFT": price}, 3)
        await poll_group(engine, clock, dict.fromkeys(cfg.symbols, price), 5)
        assert await pushes(engine) == [
            (utc(16, 15), "news_and_move", title, "single_source") for title in (eps, revenue)
        ]
        [group] = await bus_events(engine, "alert_deferred")
        assert (group.ts, group.payload["kind"]) == (utc(16, 19), "market_wide")
        [item] = (await engine.build_digest("wake")).items
        assert item.alert_id == group.payload["id"]
        assert item.move_pct == pytest.approx(sign * 4.5)

    async with durable(tmp_path / "db", fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, flat, 1)
        await ingest(engine, clock, revenue, "reuters", ticker="MSFT")
        clock.advance(60)
        if not restart:
            await finish(engine)
    if restart:
        async with durable(tmp_path / "db", fake, clock, cfg, sql_log=True) as engine:
            await finish(engine)


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("restart", [False, True])
async def test_revenue_step_precedes_later_eps_move(tmp_path, sign, restart):
    clock = FakeClock(utc(16, 12))
    fake = FakeMongo()
    cfg = settings(trigger=4)
    eps = "Nvidia Q3 EPS $0.81"
    revenue = "Nvidia Q3 revenue $32 billion"

    async def finish(engine):
        await ingest(engine, clock, revenue, "bloomberg")
        await poll_group(engine, clock, {"NVDA": 100 + sign * 4.5}, 3)
        clock.advance(34 * 60)
        await poll_group(engine, clock, {"NVDA": 100 + sign * 2}, 3)
        assert await pushes(engine) == [
            (utc(16, 15), "news_and_move", revenue, "single_source"),
            (utc(16, 51), "early_move", eps, "single_source"),
        ]
        assert not (await engine.build_digest("wake")).items

    async with durable(tmp_path / "db", fake, clock, cfg, sql_log=True) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        await ingest(engine, clock, eps, "reuters")
        [item] = (await engine.build_digest("wake")).items
        assert item.headline == eps
        clock.advance(60)
        if not restart:
            await finish(engine)
    if restart:
        async with durable(tmp_path / "db", fake, clock, cfg, sql_log=True) as engine:
            await finish(engine)


@pytest.mark.parametrize("later", [UNDATED_REVENUE, REVENUE])
async def test_historical_preview_keeps_different_releases_separate(tmp_path, later):
    start = datetime(2026, 8, 19, 8, 40, tzinfo=UTC)
    clock = FakeClock(start)
    async with durable(tmp_path / "db", FakeMongo(), clock, settings(trigger=4)) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        await ingest(engine, clock, Q2[0], "reuters")
        await engine.build_digest("wake")
        clock.advance(91 * 86400)
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        await ingest(engine, clock, later, "bloomberg")
        preview = await engine.digest_builder.preview(start, clock.now())
        assert sorted(item.headline for item in preview.items) == sorted([Q2[0], later])
        assert await pushes(engine) == []


@pytest.mark.parametrize("titles", list(permutations((EPS, UNDATED_REVENUE, Q2[0]))))
async def test_unlabelled_quarter_cannot_choose_between_two_eps_reports(tmp_path, titles):
    clock = FakeClock(utc(8, 55))
    async with durable(tmp_path / "db", FakeMongo(), clock, settings(trigger=4)) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        for title, outlet in zip(titles, ["reuters", "bloomberg", "wsj"], strict=True):
            await ingest(engine, clock, title, outlet, utc(8, 56))
            clock.advance(60)
        wake = await engine.build_digest("wake")
        assert sorted(item.headline for item in wake.items) == sorted(titles)
        assert await pushes(engine) == []


@pytest.mark.parametrize(
    "titles",
    [(ACTIVE, PASSIVE), (EPS, REVENUE), (EPS, UNDATED_REVENUE), (UNDATED_REVENUE, EPS)],
)
async def test_both_links_reach_preview_wake_and_latest(tmp_path, titles):
    clock = FakeClock(utc(8, 55))
    async with durable(
        tmp_path / "db", FakeMongo(), clock, settings(trigger=4), sql_log=True
    ) as engine:
        await poll_group(engine, clock, {"NVDA": 100}, 1)
        for title, outlet in zip(titles, ["reuters", "bloomberg"], strict=True):
            await ingest(engine, clock, title, outlet, utc(8, 56))
            clock.advance(60)
        urls = {"https://reuters.com/0856", "https://bloomberg.com/0857"}
        app = create_app(engine.settings, engine=engine)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            [preview] = (await client.get("/digest")).json()["items"]
            assert set(preview["urls"]) == urls
            wake = await engine.build_digest("wake")
            [latest] = (await client.get("/digests/latest")).json()["items"]
        [event] = await bus_events(engine, "digest")
        [item] = wake.items
        assert item.model_dump(mode="json") == latest == event.payload["items"][0]
        assert len(event.payload["items"]) == 1
        assert set(item.urls) == urls
        stored = await engine.store.latest_digest()
        assert len(stored.items) == len(stored.alert_ids) == 2
        assert all("urls" not in i.model_dump() for i in stored.items)
        assert item.moves_pct == tuple(i.move_pct for i in stored.items)
        [line] = engine.digest_builder.as_lines(wake)
        feed = render("digest", event.payload)
        assert all(url in line and url in feed for url in urls)
        assert await pushes(engine) == []
