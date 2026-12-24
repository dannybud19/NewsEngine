"""Compare O-71(f) deliveries with main through the real quote, news and wake paths."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from datetime import timedelta
from itertools import permutations, product
from pathlib import Path

import pytest

from newsengine.clock import FakeClock
from tests.fakes.market import FakeMarket, bus_events, engine_settings, et, make_engine
from tests.fakes.prices import quote
from tests.unit.cluster.helpers import make_article

DAY = (2026, 12, 16)
STARTS = [(9, 30), (10, 0), (12, 56), (14, 0), (16, 0)]
RESTART_SEEDS = (*range(240000, 241600), *range(810000, 811600))
TICKERS = ("AAPL", "MSFT", "NVDA")
PRODUCT = "Apple unveils new iPhone lineup"
CEO = "Apple CEO Tim Cook resigns"
TAKEOVER = "Oracle to acquire Apple for $400 billion"
CASES = list(
    product(
        ("critical", "ceo", "product", "none"),
        ("free", "used", "deferred"),
        ("below", "at", "later"),
        (-1, 1),
        (False, True),  # reversal after a group
        (False, True),  # quiet
        permutations(TICKERS),
    )
)


STEP_CASES = list(
    product(
        (3, 4),
        (3.5, 4.0, 4.5),
        (False, True),  # continue to the next rung
        [(None, 0), *product((PRODUCT, CEO), (0, 2, 4))],
        (-1, 1),
        (False, True),
        permutations(TICKERS),
    )
)


async def poll_group(engine, clock, prices, minutes, *, backfill=False):
    for _ in range(minutes):
        now = clock.now()
        quotes = [
            quote(
                price,
                now,
                pc=100,
                pc_date=engine.book.expected_close(engine.calendar.session_day(now)).date(),
                ticker=symbol,
            )
            for symbol, price in prices.items()
        ]
        for q in quotes:
            engine.book.update(q)
        if backfill:
            engine.observe_all(now)
            for symbol in engine.symbols:
                engine.gates.observe(symbol, engine.book.state(symbol, now), now)
                await engine.evaluate(symbol, now, is_backfill=True)
        else:
            await engine.on_price_quotes(quotes, now)
        clock.advance(60)


async def outcome(news, cap, peers, sign, reversal, quiet, order):
    # Seed the opposite move before the close of UK work hours, expiring
    # its cooldown only for a free reversal. The deferred seed is a backfill.
    start = et(*DAY, 13 if quiet else 11, 15)
    clock = FakeClock(start - timedelta(minutes=75 if cap == "free" else 30))
    cfg = engine_settings()
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    flat = dict.fromkeys(order, 100.0)
    await poll_group(engine, clock, flat, 1)
    if reversal or cap != "free":
        prior = (
            dict.fromkeys(order, 100 - sign * 4.5)
            if reversal
            else {**flat, "AAPL": 100 - sign * 4.5}
        )
        await poll_group(engine, clock, prior, 4, backfill=cap == "deferred")
        [seed] = await engine.store.alerts()
        assert (seed.kind.value == "market_wide") == reversal
        assert seed.deferred == (cap == "deferred")
        assert (seed.tier.value == "interrupt") == (cap != "deferred")
        await poll_group(engine, clock, flat, 3)
    clock.advance((start - clock.now()).total_seconds())
    await poll_group(engine, clock, flat, 1)
    assert engine.gates.quiet.is_quiet(clock.now()) == quiet
    previous = engine.gates.last_interrupt.get("AAPL")
    assert bool(previous and clock.now() - previous[0] < timedelta(hours=1)) == (cap == "used")
    if news == "critical":
        await engine.on_news(
            [
                make_article("Microsoft to acquire Apple for $500 billion", "AAPL", clock.now()),
                make_article(
                    "Microsoft agrees to buy Apple", "AAPL", clock.now(), outlet="bloomberg"
                ),
            ]
        )
        [story] = engine.clusterer.stories("AAPL")
        assert story.corroboration.value == "confirmed"
    elif news != "none":
        await engine.on_news([make_article(CEO if news == "ceo" else PRODUCT, "AAPL", clock.now())])
    move = 100 + sign * 4.5
    if peers == "later":
        await poll_group(engine, clock, {**flat, "AAPL": move}, 4)
    peer = 100 + sign * {"below": 3.2, "at": 4.0, "later": 4.5}[peers]
    await poll_group(engine, clock, {**dict.fromkeys(order, peer), "AAPL": move}, 5)
    return await deliveries(engine)


def visible_tickers(item, row):
    if not row.members or item.story_id:
        return row.tickers
    return [ticker for ticker in row.tickers if ticker in item.headline]


async def deliveries(engine):
    digest = await engine.build_digest("wake")
    rows = {a.id: a for a in await engine.store.alerts()}
    pushes = [
        dict(e.payload, delivered_at=e.ts.isoformat()) for e in await bus_events(engine, "alert")
    ]
    for push in pushes:
        # Trace strings describe internal gate decisions. O-76 adds two
        # fields on this branch, both measured against the fixture's $100.
        push.pop("gate_trace")
        # Publish the real alert timestamps, not the pump's wall clock.
        push["stored_members"] = rows[push["id"]].members
        if "prev_close_price" in push:
            assert push.pop("prev_close_price") == 100
            assert push.pop("move_prev_close_pct") == push["move_pct"]
    result = {
        "pushes": pushes,
        "digest": [
            dict(
                item.model_dump(mode="json"),
                kind=rows[item.alert_id].kind.value,
                tickers=visible_tickers(item, rows[item.alert_id]),
                stored_members=rows[item.alert_id].members,
                created_at=rows[item.alert_id].created_at.isoformat(),
                delivered_at=digest.created_at.isoformat(),
                ladder_level=rows[item.alert_id].ladder_level,
                # Only a ladder or a group has a step direction to compare.
                direction=(
                    rows[item.alert_id].direction
                    if rows[item.alert_id].ladder_level or rows[item.alert_id].members
                    else None
                ),
            )
            for item in digest.items
        ]
        if digest
        else [],
    }
    await engine.stop()
    return result


async def steps(trigger, initial, climb, news, sign, quiet, order):
    clock = FakeClock(et(*DAY, 14 if quiet else 10, 0))
    cfg = engine_settings(price={"trigger_pct": trigger})
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    await poll_group(engine, clock, dict.fromkeys(order, 100.0), 1)
    prices = dict.fromkeys(order, 100 + sign * initial)
    headline, polls = news
    await poll_group(engine, clock, prices, polls)
    if headline:
        await send_news(engine, clock, "AAPL", headline)
    await poll_group(engine, clock, prices, 4 - polls)
    fired = {tk: sorted(engine.gates.ladders[tk].fired) for tk in order}
    if climb:
        prices = dict.fromkeys(order, 100 + sign * (4.5 if initial < 4 else 7.5))
    await poll_group(engine, clock, prices, 5)
    final = {tk: sorted(engine.gates.ladders[tk].fired) for tk in order}
    result = await deliveries(engine)
    result["fired"] = json.loads(json.dumps([fired, final]))
    return result


async def send_news(engine, clock, ticker, headline):
    outlets = ["reuters", "bloomberg"] if headline == TAKEOVER else ["reuters"]
    await engine.on_news(
        [make_article(headline, ticker, clock.now(), outlet=outlet) for outlet in outlets]
    )


async def random_headlines(seed, *, restart=False, missing_close=False, breakthrough=None):
    """Reproduce a poll and news schedule independently of hash or iteration order."""
    rng = random.Random(seed)
    start = rng.choice(STARTS)
    if missing_close:
        start = (16, 0)
    clock = FakeClock(et(*DAY, *start))
    cfg = engine_settings(
        price={"trigger_pct": rng.choice([3, 4])},
        alerts={"quiet_breakthrough_pct": breakthrough},
    )
    order = [*TICKERS, *rng.sample(["GOOGL", "AMZN"], rng.randrange(3))]
    rng.shuffle(order)
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    await poll_group(engine, clock, dict.fromkeys(order, 100.0), 1)
    sign = rng.choice([-1, 1])
    prices = dict.fromkeys(order, 100 + sign * rng.choice([3.2, 3.5, 4.0, 4.5, 7.5]))
    reverse = rng.choice([None, None, 5, 7])
    apple_poll = rng.randrange(9)
    apple = rng.choice([PRODUCT, CEO, TAKEOVER, "Apple Q3 earnings beat estimates"])
    microsoft_poll = rng.choice([None, 5, 7, 8])
    restart_poll = rng.choice([4, 6, 8]) if restart else None
    for poll in range(14 if restart else 10):
        if poll == restart_poll:
            await engine.stop()
            engine = make_engine(
                clock, FakeMarket(clock), cfg=cfg, store=engine.store, event_log=engine.event_log
            )
            await engine.start(run_children=False)
            if start == (16, 0) and not missing_close:
                # A memory-only restart loses the bell print. Supply the
                # same recorded close so O-76 keeps its pre-restart reference.
                for ticker in order:
                    engine.book.seed_close(ticker, engine.calendar.session_day(clock.now()), 100)
        if restart and poll == 10:
            prices[rng.choice(order)] = 100 + sign * 7.5
            if "AMZN" in order:
                await send_news(engine, clock, "AMZN", "Amazon CEO resigns")
        if poll == apple_poll:
            await send_news(engine, clock, "AAPL", apple)
        if poll == microsoft_poll:
            await send_news(engine, clock, "MSFT", "Microsoft CEO resigns")
        if poll == reverse:
            sign *= -1
            prices = dict.fromkeys(order, 100 + sign * 4.5)
        for ticker in order:
            if rng.random() < 0.2:
                prices[ticker] = 100 + sign * rng.choice([0, 3.2, 3.5, 4.0, 4.5, 7.5])
        await poll_group(engine, clock, prices, 1)
    fired = {tk: [list(step) for step in sorted(engine.gates.ladders[tk].fired)] for tk in order}
    result = await deliveries(engine)
    result["fired"] = fired
    if missing_close:
        restarted_at = et(*DAY, 16, 1) + timedelta(minutes=restart_poll)
        for row in result["pushes"]:
            if row["delivered_at"] >= restarted_at.isoformat():
                assert row["reference_type"] == "prev_regular_close"
    result["trigger"] = cfg.price.trigger_pct
    return result


@pytest.mark.parametrize("order", list(permutations(TICKERS)))
@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("delay", [0, 4])
async def test_direct_four_and_first_rung_peers(order, quiet, sign, delay):
    clock = FakeClock(et(*DAY, 14 if quiet else 10, 0))
    cfg = engine_settings(price={"trigger_pct": 3})
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    flat = dict.fromkeys(order, 100.0)
    await poll_group(engine, clock, flat, 1)
    apple = 100 + sign * 4.5
    await poll_group(engine, clock, {**flat, "AAPL": apple}, delay)
    await poll_group(engine, clock, {**dict.fromkeys(order, 100 + sign * 3.5), "AAPL": apple}, 5)
    result = await deliveries(engine)
    rows = result["digest" if quiet else "pushes"]
    assert not result["pushes" if quiet else "digest"]
    assert len(rows) == 2
    own, group = sorted(rows, key=lambda row: row["kind"], reverse=True)
    assert own["kind"] == "price_only" and own["tickers"] == ["AAPL"]
    assert own["ladder_level"] == 4 and own["move_pct"] == sign * 4.5
    assert group["kind"] == "market_wide" and group["move_pct"] == pytest.approx(sign * 3.5)
    if not quiet:
        assert rows[0] == (own if delay or order[0] == "AAPL" else group)
    # A group published first cannot rely on a future interrupt.
    expected = set(TICKERS) if not quiet and rows[0] == group else {"MSFT", "NVDA"}
    assert set(group["tickers"]) == expected


@pytest.mark.parametrize("order", list(permutations(TICKERS)))
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("next_move", [-5.5, 5.5, 7.5, -4.0, None])
async def test_wake_group_tracks_selected_crossing(order, sign, next_move):
    clock = FakeClock(et(*DAY, 14, 0))
    cfg = engine_settings(price={"trigger_pct": 3})
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    flat = dict.fromkeys(order, 100.0)
    await poll_group(engine, clock, flat, 1)
    prices = {**dict.fromkeys(order, 100 + sign * 3.5), "AAPL": 100 + sign * 4.5}
    await poll_group(engine, clock, prices, 5)
    if next_move is None:
        await send_news(engine, clock, "AAPL", PRODUCT)
    else:
        await poll_group(engine, clock, flat, 3)
        await poll_group(engine, clock, {**flat, "AAPL": 100 + sign * next_move}, 5)
    result = await deliveries(engine)
    assert not result["pushes"]
    own, group = sorted(result["digest"], key=lambda row: row["kind"], reverse=True)
    assert own["kind"] == "price_only" and own["tickers"] == ["AAPL"]
    if next_move is None:
        assert own["headline"] == PRODUCT
    replaced = next_move is not None and abs(next_move) > 4.5
    assert own["move_pct"] == pytest.approx(sign * (next_move if replaced else 4.5))
    assert group["kind"] == "market_wide" and group["move_pct"] == pytest.approx(sign * 3.5)
    expected = set(TICKERS) if replaced else {"MSFT", "NVDA"}
    assert set(group["tickers"]) == expected
    assert ("AAPL" in group["headline"]) == replaced


@pytest.mark.parametrize("seed", [240208, 240303, 240423, 240727, 810218, 810499])
async def test_restart_keeps_original_step_after_deferred_reversal(seed):
    result = await random_headlines(seed, restart=True)
    groups = [row for row in result["digest"] if row["kind"] == "market_wide"]
    assert len(groups) == (2 if seed == 240208 else 1)
    assert [4, "up", 0] in result["fired"]["AAPL"]
    assert ([4, "down", 0] in result["fired"]["AAPL"]) == (seed != 240303)


async def test_group_preserves_digest_selection_on_reversal():
    result = await random_headlines(198)
    [company] = [row for row in result["digest"] if row["story_id"]]
    assert company["kind"] == "news_and_move" and company["ticker"] == "MSFT"
    assert company["headline"] == "Microsoft CEO resigns"


async def test_group_does_not_hide_rearmed_step():
    result = await random_headlines(2938)
    assert result["fired"]["AAPL"] == [[4, "up", 0], [4, "up", 1]]


@pytest.mark.parametrize("headline", [PRODUCT, CEO, TAKEOVER])
@pytest.mark.parametrize("quiet", [True, False])
@pytest.mark.parametrize("sign", [-1, 1])
async def test_news_after_group(headline, quiet, sign):
    result = await steps(4, 4.5, False, (headline, 4), sign, quiet, TICKERS)
    [group] = result["digest" if quiet else "pushes"]
    assert group["kind"] == "market_wide" and set(group["tickers"]) == set(TICKERS)
    assert group["move_pct"] == sign * 4.5
    if quiet:
        assert group["headline"] == headline and group["story_id"]
        assert not result["pushes"]
    elif headline == PRODUCT:
        assert not result["digest"]
    else:
        # O-98: the group never showed this news, so it is one row of the next digest
        [row] = result["digest"]
        assert row["tickers"] == ["AAPL"] and row["headline"] == headline
        assert row["tier"] == "digest"


@pytest.mark.parametrize("sign", [-1, 1])
async def test_direct_second_rung_is_individual(sign):
    result = await steps(3, 4.5, False, (None, 0), sign, False, TICKERS)
    assert [push["tickers"] for push in result["pushes"]] == [["AAPL"], ["MSFT"]]
    [last] = result["digest"]
    assert last["tickers"] == ["NVDA"]
    assert all(row["ladder_level"] == 4 for row in [*result["pushes"], last])


@pytest.mark.parametrize("sign", [-1, 1])
async def test_deferred_headline_climbs_before_wake(sign):
    result = await steps(3, 3.5, True, (CEO, 0), sign, True, TICKERS)
    assert not result["pushes"]
    headline, *peers, group = result["digest"]
    assert headline["headline"] == CEO and headline["move_pct"] == sign * 4.5
    assert [row["ticker"] for row in peers] == ["MSFT", "NVDA"]
    assert all(row["ladder_level"] == 4 for row in [headline, *peers])
    assert group["tickers"] == ["MSFT", "AAPL", "NVDA"]
    assert group["move_pct"] == pytest.approx(sign * 3.5)
    assert "MSFT, AAPL, NVDA" in group["headline"]


@pytest.mark.parametrize("sign", [-1, 1])
async def test_group_does_not_spend_next_step(sign):
    result = await steps(3, 3.5, True, (CEO, 4), sign, False, TICKERS)
    assert all([level for level, _, _ in fired] == [3] for fired in result["fired"][0].values())
    group, apple = result["pushes"]
    assert group["kind"] == "market_wide" and group["move_pct"] == pytest.approx(sign * 3.5)
    assert apple["tickers"] == ["AAPL"] and CEO in apple["reason"]
    assert apple["move_pct"] == sign * 4.5 and apple["ladder_level"] == 4


@pytest.mark.parametrize("trigger,initial", [(3, 3.5), (4, 4.5)])
async def test_deferred_headline_climbing_before_wake(trigger, initial):
    result = await steps(trigger, initial, True, (PRODUCT, 0), 1, True, TICKERS)
    [group] = [row for row in result["digest"] if row["kind"] == "market_wide"]
    [apple] = [row for row in result["digest"] if row["headline"] == PRODUCT]
    assert "AAPL" in group["headline"] and set(group["tickers"]) == set(TICKERS)
    assert group["move_pct"] == pytest.approx(initial)
    assert apple["ladder_level"] > trigger


@pytest.mark.parametrize("news", ["ceo", "product"])
@pytest.mark.parametrize("sign", [-1, 1])
async def test_capped_apple_with_subtrigger_peers(news, sign):
    result = await outcome(news, "used", "below", sign, False, False, TICKERS)
    first, *later = result["pushes"]
    assert first["kind"] == "price_only"
    if news == "ceo":
        [apple] = later
        assert apple["kind"] == "news_and_move" and CEO in apple["reason"]
    else:
        assert not later
        assert any(PRODUCT in row["headline"] for row in result["digest"])


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("order", list(permutations(TICKERS)))
@pytest.mark.parametrize("climb", [False, True])
async def test_group_before_company_confirmation(sign, order, climb):
    clock = FakeClock(et(*DAY, 14, 0))
    cfg = engine_settings()
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    prices = dict.fromkeys(order, 100 + sign * 4.5)
    await poll_group(engine, clock, {**dict.fromkeys(order, 100), "MSFT": prices["MSFT"]}, 2)
    await poll_group(engine, clock, prices, 1)
    [group] = await engine.store.alerts()
    assert group.deferred and set(group.members) == set(order)
    await engine.on_news([make_article(PRODUCT, "AAPL", clock.now())])
    await poll_group(engine, clock, prices, 4)
    if climb:
        await poll_group(engine, clock, {**prices, "AAPL": 100 + sign * 7.5}, 4)
    digest = await engine.build_digest("wake")
    assert not await bus_events(engine, "alert")
    [headline, move] = digest.items
    assert headline.headline == PRODUCT and headline.story_id
    assert headline.move_pct == sign * (7.5 if climb else 4.5)
    assert ("AAPL" in move.headline) == climb
    assert move.alert_id == group.id and move.move_pct == sign * 4.5
    await engine.stop()


@pytest.mark.parametrize("order", list(permutations(TICKERS)))
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("peers", ["opposite", "same", "group"])
async def test_last_hourly_slot_respects_watchlist_order(order, sign, peers):
    clock = FakeClock(et(*DAY, 10, 0))
    cfg = engine_settings()
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    flat = dict.fromkeys(order, 100.0)
    await poll_group(engine, clock, flat, 1)
    await poll_group(engine, clock, {**flat, "AAPL": 100 - sign * 4.5}, 4)
    await poll_group(engine, clock, flat, 4)
    prices = {**flat, "MSFT": 100 + sign * (-4.5 if peers == "opposite" else 4.5)}
    if peers == "group":
        prices["NVDA"] = 100 + sign * 3.2
    await poll_group(engine, clock, prices, 1)
    headline = "Apple Q3 earnings beat estimates"
    await engine.on_news([make_article(headline, "AAPL", clock.now())])
    await poll_group(engine, clock, {**prices, "AAPL": 100 + sign * 4.5}, 4)
    first, last = await bus_events(engine, "alert")
    assert first.payload["tickers"] == ["AAPL"] and first.payload["priority"] == 2
    if order.index("AAPL") < order.index("MSFT"):
        assert last.payload["tickers"] == ["AAPL"]
        assert last.payload["priority"] == 1 and headline in last.payload["reason"]
    else:
        assert last.payload["tickers"][0] == "MSFT"
        assert last.payload["kind"] == ("market_wide" if peers == "group" else "price_only")
    await engine.stop()


@pytest.mark.parametrize(
    "order",
    [*permutations((*TICKERS, "GOOGL")), *permutations(("AAPL", "MSFT", "GOOGL"))],
)
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("used", ["AAPL", "GOOGL"])
async def test_group_competes_for_last_slot(order, sign, used):
    clock = FakeClock(et(*DAY, 10, 0))
    cfg = engine_settings()
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    flat = dict.fromkeys(order, 100.0)
    await poll_group(engine, clock, flat, 1)
    await poll_group(engine, clock, {**flat, used: 100 - sign * 4.5}, 4)
    await poll_group(engine, clock, flat, 4)
    prices = {
        "MSFT": 100 + sign * 4.5,
        "GOOGL": 100 + sign * 3.2,
        "AAPL": 100.0,
    }
    if "NVDA" in order:
        prices["NVDA"] = 100 - sign * 4.5
    await poll_group(engine, clock, prices, 1)
    await engine.on_news([make_article(PRODUCT, "AAPL", clock.now())])
    prices["AAPL"] = 100 + sign * 4.5
    await poll_group(engine, clock, prices, 4)
    first, last = await bus_events(engine, "alert")
    assert first.payload["tickers"] == [used]
    winner = next(t for t in order if t not in (used, "GOOGL"))
    assert last.payload["tickers"][0] == winner
    if winner == "AAPL":
        assert PRODUCT in last.payload["reason"]
    else:
        digest = await engine.build_digest("wake")
        assert any(row.headline == PRODUCT for row in digest.items)
    await engine.stop()


async def signed_engine(trigger, hour, order=("MSFT", "NVDA", "AAPL")):
    clock = FakeClock(et(*DAY, hour, 0))
    cfg = engine_settings(price={"trigger_pct": trigger})
    by_symbol = {t.symbol: t for t in cfg.tickers}
    cfg.tickers = [by_symbol[t] for t in order]
    engine = make_engine(clock, FakeMarket(clock), cfg=cfg)
    await engine.start(run_children=False)
    await poll_group(engine, clock, dict.fromkeys(order, 100), 1)
    return engine, clock


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("restart", [False, True])
async def test_group_update_keeps_original_peer_crossing(sign, restart):
    order = (*TICKERS, "GOOGL")
    engine, clock = await signed_engine(4, 10, order)
    flat = dict.fromkeys(order, 100)
    price = 100 + sign * 4.5
    await poll_group(engine, clock, {**flat, "AAPL": price}, 4)
    group_prices = {**dict.fromkeys(TICKERS, price), "GOOGL": 100}
    await poll_group(engine, clock, group_prices, 4)
    apple, group = await bus_events(engine, "alert")
    assert apple.payload["tickers"] == ["AAPL"]
    assert set(group.payload["members"]) == {"MSFT", "NVDA"}
    await poll_group(engine, clock, {**group_prices, "AAPL": 100}, 1)
    assert engine.gates.ladders["AAPL"].arm == 1
    if restart:
        await engine.stop()
        engine = make_engine(
            clock,
            FakeMarket(clock),
            cfg=engine.settings,
            store=engine.store,
            event_log=engine.event_log,
        )
        await engine.start(run_children=False)
    await poll_group(engine, clock, {**group_prices, "AAPL": 100, "GOOGL": price}, 4)
    [update] = await bus_events(engine, "alert_updated")
    assert update.payload["id"] == group.payload["id"]
    assert set(engine.gates.alerts[group.payload["id"]].members) == set(order)
    assert set(update.payload["members"]) == {"MSFT", "NVDA", "GOOGL"}
    assert "4 movers, 1 shown separately" in update.payload["reason"]
    await engine.stop()


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("hour", [10, 14])
async def test_prior_move_cannot_cover_rearmed_peer(sign, hour):
    engine, clock = await signed_engine(4, hour)
    flat = dict.fromkeys(TICKERS, 100)
    await poll_group(engine, clock, {**flat, "AAPL": 100 + sign * 4.5}, 5)
    await poll_group(engine, clock, flat, 5)
    await poll_group(engine, clock, dict.fromkeys(TICKERS, 100 + sign * 4.5), 5)
    assert engine.gates.ladders["AAPL"].arm == 1
    result = await deliveries(engine)
    if hour == 10:
        apple, group = result["pushes"]
        assert apple["tickers"] == ["AAPL"] and apple["arm"] == 0
        assert set(group["members"]) == set(TICKERS) and "AAPL" in group["reason"]
    else:
        apple, group = result["digest"]
        assert apple["tickers"] == ["AAPL"] and apple["move_pct"] == sign * 4.5
        assert set(group["tickers"]) == set(TICKERS) and "AAPL" in group["headline"]


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("initial", [4.25, 4.75])
@pytest.mark.parametrize("restart", [False, True])
async def test_wake_group_matches_displayed_rebound(sign, initial, restart):
    engine, clock = await signed_engine(4, 14)
    await send_news(engine, clock, "AAPL", PRODUCT)
    flat = dict.fromkeys(TICKERS, 100)
    await poll_group(engine, clock, {**flat, "AAPL": 100 + sign * initial}, 5)
    await poll_group(engine, clock, flat, 5)
    await poll_group(engine, clock, dict.fromkeys(TICKERS, 100 + sign * 4.5), 5)
    if restart:
        await engine.stop()
        engine = make_engine(
            clock,
            FakeMarket(clock),
            cfg=engine.settings,
            store=engine.store,
            event_log=engine.event_log,
        )
        await engine.start(run_children=False)
    [story] = [row for row in await engine.store.alerts() if row.story_id]
    assert story.arm == 0 and engine.gates.ladders["AAPL"].arm == 1
    result = await deliveries(engine)
    assert not result["pushes"]
    own, group = result["digest"]
    assert own["headline"] == PRODUCT and own["move_pct"] == sign * max(initial, 4.5)
    assert set(group["stored_members"]) == set(TICKERS)
    expected = {"MSFT", "NVDA"} if initial < 4.5 else set(TICKERS)
    assert set(group["tickers"]) == expected


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("initial", [3.5, 4.25])
@pytest.mark.parametrize(
    "timing", ["direct", "same_poll", "later_poll", "climb_before_group", "climb_after_group"]
)
async def test_rearmed_apple_at_three_percent_trigger(sign, initial, timing):
    from bson import BSON
    from bson.codec_options import CodecOptions

    from newsengine.alerts.presentation import present_group
    from newsengine.store.mongo import alert_from_doc, alert_to_doc

    engine, clock = await signed_engine(3, 14)
    clock.advance(0.123456)
    await send_news(engine, clock, "AAPL", PRODUCT)
    flat = dict.fromkeys(TICKERS, 100)
    await poll_group(engine, clock, {**flat, "AAPL": 100 + sign * initial}, 5)
    await poll_group(engine, clock, flat, 5)
    peers = dict.fromkeys(TICKERS, 100 + sign * 3.5)
    apple = 100 + sign * 4.5
    if timing in ("same_poll", "later_poll"):
        delay = 1 if timing == "same_poll" else 2
        await poll_group(engine, clock, {**peers, "AAPL": 100}, delay)
    elif timing == "climb_after_group":
        await poll_group(engine, clock, peers, 5)
    elif timing == "climb_before_group":
        await poll_group(engine, clock, {**flat, "AAPL": peers["AAPL"]}, 3)
        await poll_group(engine, clock, {**flat, "AAPL": apple}, 3)
    await poll_group(engine, clock, {**peers, "AAPL": apple}, 5)
    result = await deliveries(engine)
    assert not result["pushes"]
    own, group = result["digest"]
    assert own["headline"] == PRODUCT and own["move_pct"] == sign * 4.5
    assert group["move_pct"] == pytest.approx(sign * 3.5)
    assert set(group["stored_members"]) == set(TICKERS)
    expected = {"MSFT", "NVDA"} if timing in ("direct", "same_poll") else set(TICKERS)
    assert set(group["tickers"]) == expected

    # The archived digest reads millisecond timestamps from BSON while
    # string-valued traces retain the original microseconds.
    archived = {}
    for row in await engine.store.alerts():
        doc = BSON.encode(alert_to_doc(row)).decode(codec_options=CodecOptions(tz_aware=True))
        archived[row.id] = alert_from_doc(doc)
    restored = archived[group["alert_id"]]
    assert restored.created_at.microsecond == 123000
    rendered = present_group(restored, [archived[own["alert_id"]]], engine.settings)
    assert set(rendered.members) == expected


@pytest.mark.parametrize("sign", [-1, 1])
async def test_deferred_reversal_keeps_original_arm_on_restart(sign):
    engine, clock = await signed_engine(4, 14)
    await send_news(engine, clock, "AAPL", PRODUCT)
    flat = dict.fromkeys(TICKERS, 100)
    for move in (-4.5, 0, 7.5):
        await poll_group(engine, clock, {**flat, "AAPL": 100 + sign * move}, 5)
    await engine.stop()
    engine = make_engine(
        clock,
        FakeMarket(clock),
        cfg=engine.settings,
        store=engine.store,
        event_log=engine.event_log,
    )
    await engine.start(run_children=False)
    direction = "down" if sign > 0 else "up"
    ladder = engine.gates.ladders["AAPL"]
    assert ladder.arm == 1 and ladder.fired == {(4, direction, 0), (7, direction, 0)}
    await poll_group(engine, clock, {**flat, "AAPL": 100 - sign * 7.5}, 5)
    assert (7, direction, 1) in ladder.fired
    await engine.stop()


async def test_missing_close_retains_product_at_wake():
    result = await random_headlines(960036, restart=True, missing_close=True, breakthrough=4.5)
    assert [row["kind"] for row in result["pushes"]] == ["price_only", "price_only"]
    product, group = result["digest"]
    assert product["headline"] == PRODUCT and product["move_pct"] == 4
    assert group["stored_members"] == ["MSFT", "AAPL", "AMZN", "NVDA"]


async def test_capped_apple_reversal_with_google():
    order = ("NVDA", "GOOGL", "AAPL")
    engine, clock = await signed_engine(3, 10, order)
    prices = {"NVDA": 103.5, "AAPL": 104.5, "GOOGL": 104.5}
    await poll_group(engine, clock, prices, 10)
    await poll_group(engine, clock, {**prices, "AAPL": 94.5}, 5)
    result = await deliveries(engine)
    group, google = result["pushes"]
    assert group["members"] == ["NVDA", "AAPL", "GOOGL"] and "AAPL" in group["reason"]
    assert google["tickers"] == ["GOOGL"] and google["ladder_level"] == 4
    [apple] = result["digest"]
    assert apple["ticker"] == "AAPL" and apple["move_pct"] == -5.5


async def test_superseded_group_preserves_amazon_ceo_step():
    order = ("MSFT", "NVDA", "AMZN")
    engine, clock = await signed_engine(4, 14, order)
    prices = dict.fromkeys(order, 96)
    await poll_group(engine, clock, {**dict.fromkeys(order, 100), "MSFT": 96}, 2)
    await poll_group(engine, clock, prices, 1)
    await send_news(engine, clock, "AMZN", "Amazon CEO resigns")
    await poll_group(engine, clock, prices, 4)
    await send_news(engine, clock, "MSFT", "Microsoft CEO resigns")
    await poll_group(engine, clock, {**prices, "MSFT": 92.5}, 5)
    result = await deliveries(engine)
    assert not result["pushes"]
    assert all(row["kind"] != "market_wide" for row in result["digest"])
    [amazon] = [row for row in result["digest"] if row["headline"] == "Amazon CEO resigns"]
    assert amazon["ladder_level"] == 4 and amazon["move_pct"] == -4.0


@pytest.mark.parametrize("hour", [10, 14])
@pytest.mark.parametrize("order", [("MSFT", "NVDA", "AAPL"), ("NVDA", "MSFT", "AAPL")])
async def test_trimmed_group_explains_other_movers(hour, order):
    engine, clock = await signed_engine(3, hour, order)
    await poll_group(engine, clock, {"MSFT": 103.5, "AAPL": 104.5, "NVDA": 104.5}, 5)
    result = await deliveries(engine)
    [group] = [r for r in result["pushes"] + result["digest"] if r["kind"] == "market_wide"]
    assert set(group["stored_members"]) == set(TICKERS)
    count = 2 if hour == 14 else order.index("MSFT")
    assert len(group["tickers"]) == 3 - count
    if count:
        assert f"3 movers, {count} shown separately" in (group.get("reason") or group["headline"])
    else:
        assert "shown separately" not in group["reason"] and set(group["members"]) == set(order)


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("order", [("MSFT", "NVDA", "AAPL"), ("AAPL", "MSFT", "NVDA")])
async def test_event_log_only_restart_recovers_full_membership(sign, order):
    engine, clock = await signed_engine(3, 10, order)
    prices = dict.fromkeys(TICKERS, 100 + sign * 3.5)
    await poll_group(engine, clock, {**prices, "AAPL": 100 + sign * 4.5}, 5)
    pushes = await bus_events(engine, "alert")
    group, apple = sorted(pushes, key=lambda e: e.payload["kind"])
    assert pushes[0] == (apple if order[0] == "AAPL" else group)
    expected = ["MSFT", "NVDA"] if pushes[0] == apple else ["MSFT", "AAPL", "NVDA"]
    assert group.payload["members"] == expected
    assert apple.payload["tickers"] == ["AAPL"]
    [original] = [a for a in await engine.store.alerts() if a.id == group.payload["id"]]
    assert set(original.members) == set(TICKERS)
    await engine.stop()

    # No saved gates, hot store or outbox. Rebuild from the rendered push alone.
    restarted = make_engine(
        clock, FakeMarket(clock), cfg=engine.settings, event_log=engine.event_log
    )
    await restarted.start(run_children=False)
    restored = restarted.gates.alerts[original.id]
    assert restored.members == restored.tickers == original.members
    assert restored.reason == original.reason
    # The later NVDA join changes only the internal trace, so there is no update event.
    assert original.gate_trace == [*restored.gate_trace, "member joined NVDA"]
    # The first delivered row owns the initial crossing, including
    # when the 4% Apple push came first and the group was shortened.
    assert (
        restarted.gates.ladders["AAPL"].alert_ids[(3, original.direction.value, 0)]
        == pushes[0].payload["id"]
    )
    await restarted.stop()


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("hour", [10, 14])
async def test_confirmed_late_takeover_after_group(hour, sign):
    engine, clock = await signed_engine(4, hour)
    prices = dict.fromkeys(TICKERS, 100 + sign * 4.5)
    await poll_group(engine, clock, prices, 4)
    await engine.on_news([make_article(TAKEOVER, "AAPL", clock.now())])
    await poll_group(engine, clock, prices, 1)
    await engine.on_news(
        [make_article("Oracle agrees to buy Apple", "AAPL", clock.now(), outlet="bloomberg")]
    )
    [story] = engine.clusterer.stories("AAPL")
    assert story.corroboration.value == "confirmed"
    result = await deliveries(engine)
    if hour == 10:
        # O-85: the group never showed the takeover, so it interrupts on its own, once
        group, row = result["pushes"]
        assert group["kind"] == "market_wide" and set(group["tickers"]) == set(TICKERS)
        assert not result["digest"] and not group["story_id"]
        assert row["kind"] == "critical_news" and row["tickers"] == ["AAPL"]
        assert "Oracle agrees to buy Apple" in row["reason"]
    else:
        [row] = result["pushes"] + result["digest"]
        assert row["kind"] == "critical_news" and row["tickers"] == ["AAPL"]
        assert not result["pushes"] and row["headline"] == story.headline
        assert row["move_pct"] == sign * 4.5 and not row["unconfirmed"]


@pytest.mark.parametrize("sign", [-1, 1])
async def test_reversal_only_matching_direction_is_omitted(sign):
    engine, clock = await signed_engine(4, 14)
    await send_news(engine, clock, "AAPL", PRODUCT)
    for direction in (sign, -sign):
        await poll_group(engine, clock, dict.fromkeys(TICKERS, 100 + direction * 4.5), 5)
    result = await deliveries(engine)
    assert not result["pushes"]
    [apple] = [item for item in result["digest"] if item["story_id"]]
    assert apple["headline"] == PRODUCT and apple["move_pct"] == sign * 4.5
    groups = {row["move_pct"]: row["headline"] for row in result["digest"] if not row["story_id"]}
    assert "AAPL" in groups[-sign * 4.5]
    assert "AAPL" not in groups[sign * 4.5]


@pytest.mark.parametrize("sign", [-1, 1])
async def test_capped_peer_keeps_live_group_mention(sign):
    engine, clock = await signed_engine(3, 10)
    prices = dict.fromkeys(TICKERS, 100 + sign * 4.5)
    prices["MSFT"] = 100 + sign * 3.5
    await poll_group(engine, clock, prices, 5)
    await poll_group(engine, clock, {**prices, "AAPL": 100 - sign * 5.5}, 5)
    result = await deliveries(engine)
    group, nvidia = result["pushes"]
    assert nvidia["tickers"] == ["NVDA"] and nvidia["move_pct"] == sign * 4.5
    [apple] = result["digest"]
    assert apple["ticker"] == "AAPL" and apple["move_pct"] == -sign * 5.5
    assert "AAPL" in group["members"] and "AAPL" in group["reason"]


@pytest.mark.parametrize("sign", [-1, 1])
async def test_displaced_group_keeps_headline_percentage(sign):
    engine, clock = await signed_engine(4, 14)
    prices = dict.fromkeys(TICKERS, 100 + sign * 4.5)
    await poll_group(engine, clock, {**dict.fromkeys(TICKERS, 100), "MSFT": prices["MSFT"]}, 2)
    await poll_group(engine, clock, prices, 1)
    await send_news(engine, clock, "AAPL", PRODUCT)
    await poll_group(engine, clock, prices, 4)
    await send_news(engine, clock, "MSFT", "Microsoft CEO resigns")
    await poll_group(engine, clock, {**prices, "MSFT": 100 + sign * 7.5}, 5)
    result = await deliveries(engine)
    assert not result["pushes"]
    assert {row["headline"]: row["move_pct"] for row in result["digest"]} == {
        PRODUCT: sign * 4.5,
        "Microsoft CEO resigns": sign * 7.5,
    }


def step_set(rows, trigger):
    """A direct jump to 4 also crosses 3. A later escalation is a separate delivery."""
    steps = set()
    for row in rows:
        level = row["ladder_level"]
        if row["kind"] == "market_wide":
            # A story replaces the member list in a digest. Only its ticker
            # and signed percentage reach the owner. Still compare every
            # stored member and the original direction below.
            if "headline" in row and row["story_id"]:
                direction = "up" if row["move_pct"] > 0 else "down"
                steps.add((row["ticker"], direction, trigger))
            else:
                steps.update((ticker, row["direction"], trigger) for ticker in row["tickers"])
        elif level is not None:
            direction = "up" if row["move_pct"] > 0 else "down"
            steps.add((row["tickers"][0], direction, level))
            if (
                trigger == 3
                and level == 4
                and any(
                    group["kind"] == "market_wide"
                    and row["tickers"][0] in group["stored_members"]
                    and row["created_at"] <= group["created_at"]
                    for group in rows
                )
            ):
                steps.add((row["tickers"][0], direction, trigger))
    return steps


def check_delivery(key, baseline, result, trigger):
    """Check the actual recipients first, then account for every field difference."""
    for channel in ("pushes", "digest"):
        before, after = baseline[channel], result[channel]
        assert step_set(before, trigger) == step_set(after, trigger), (key, channel, before, after)
        for old, new in zip(before, after, strict=True):
            if old == new:
                continue
            if channel == "pushes" and new["reference_type"] == "session_close":
                # Before a restart, the bell print and previous close are
                # both $100 here. Check which print was available at delivery.
                assert new["ref_price"] == old["ref_price"] == 100
                assert new["ref_time"] == "2026-12-16T21:00:00Z"
                assert old["reference_type"] == "prev_regular_close"
                old.update(reference_type=new["reference_type"], ref_time=new["ref_time"])
            if channel == "digest" and new["direction"] != old["direction"]:
                # Main updates the amount without its direction on deferred reversals.
                assert old["move_pct"] and new["direction"] == (
                    "up" if old["move_pct"] > 0 else "down"
                ), (key, old, new)
                old["direction"] = new["direction"]
            if old["kind"] == "market_wide" and old["tickers"] != new["tickers"]:
                original = old["tickers"]
                visible = new["tickers"]
                assert visible and visible[0] == original[0]
                assert visible == [t for t in original if t in visible]
                hidden = set(original) - set(visible)
                for ticker in hidden:
                    assert any(
                        own["tickers"] == [ticker]
                        and own["ladder_level"] in (trigger, 4)
                        and ("up" if own["move_pct"] > 0 else "down") == old["direction"]
                        and (
                            own["ladder_level"] == trigger or own["created_at"] <= old["created_at"]
                        )
                        and (channel == "digest" or own["delivered_at"] <= old["delivered_at"])
                        for own in after
                    ), (key, old, after)
                old["tickers"] = visible
                prefix = (
                    f"Market-wide move ({len(original)} movers, {len(hidden)} shown separately)"
                )
                names = ", ".join(visible)
                reason = f"{prefix}: {names} {old['direction']}."
                if channel == "pushes":
                    old.update(members=visible, reason=reason)
                else:
                    assert not old["story_id"]
                    old.update(
                        headline=f"{prefix}: {names} {old['move_pct']:+.1f}%", one_line=reason
                    )
            assert old == new, (key, old, new)
    assert baseline == result, (key, baseline, result)


def missing_close_cases():
    # Repeat every bell restart from round 9 plus fresh schedules that
    # can interrupt after hours, with no snapshot or replacement bar.
    for seed in RESTART_SEEDS:
        if random.Random(seed).choice(STARTS) == (16, 0):
            yield seed, None
    for seed in (*range(960000, 961200), *range(4925000, 4925600)):
        yield seed, (4.5, 7)[seed % 2]


@pytest.mark.parametrize("seed", [960073, 960090, 960177, 960206, 960584, 960312])
async def test_already_pushed_peer_survives_only_in_storage(seed):
    result = await random_headlines(
        seed, restart=True, missing_close=True, breakthrough=(4.5, 7)[seed % 2]
    )
    apple, *later = result["pushes"]
    [group] = [row for row in later if row["kind"] == "market_wide"]
    assert apple["tickers"] == ["AAPL"] and apple["ladder_level"] == 4
    assert apple["direction"] == group["direction"]
    assert apple["ref_price"] == group["ref_price"] == 100
    assert apple["delivered_at"] < group["delivered_at"]
    assert "AAPL" in group["stored_members"]
    assert "AAPL" not in group["tickers"]


async def differential(record, compare):
    baseline = json.loads(compare.read_text()) if compare else {}
    results = {}
    for seed in (*range(3000), *RESTART_SEEDS, *range(4922000, 4924400)):
        key = f"random-{seed}"
        results[key] = await random_headlines(seed, restart=seed >= 240000)
        if compare:
            check_delivery(key, baseline[key], results[key], results[key]["trigger"])
    for seed, breakthrough in missing_close_cases():
        key = f"missing-{seed}"
        result = await random_headlines(
            seed, restart=True, missing_close=True, breakthrough=breakthrough
        )
        results[key] = result
        if compare:
            check_delivery(key, baseline[key], result, result["trigger"])
    for case in STEP_CASES:
        key = json.dumps(case)
        result = await steps(*case)
        results[key] = result
        if compare:
            check_delivery(key, baseline[key], result, case[0])
    for case in CASES:
        key = json.dumps(case)
        result = await outcome(*case)
        results[key] = result
        if compare:
            check_delivery(key, baseline[key], result, 4)
    if record:
        record.write_text(json.dumps(results, sort_keys=True))
    else:
        assert results.keys() == baseline.keys()
    print(len(results), "grouping cases")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--compare", type=Path)
    args = parser.parse_args()
    asyncio.run(differential(args.record, args.compare))
