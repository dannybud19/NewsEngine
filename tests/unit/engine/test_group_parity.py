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


async def deliveries(engine):
    digest = await engine.build_digest("wake")
    rows = {a.id: a for a in await engine.store.alerts()}
    pushes = [dict(e.payload) for e in await bus_events(engine, "alert")]
    for push in pushes:
        # Trace strings describe internal gate decisions. O-76 adds two
        # fields on this branch, both measured against the fixture's $100.
        push.pop("gate_trace")
        if "prev_close_price" in push:
            assert push.pop("prev_close_price") == 100
            assert push.pop("move_prev_close_pct") == push["move_pct"]
    result = {
        "pushes": pushes,
        "digest": [
            dict(
                item.model_dump(mode="json"),
                kind=rows[item.alert_id].kind.value,
                tickers=rows[item.alert_id].tickers,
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


async def random_headlines(seed):
    """Reproduce a poll and news schedule independently of hash or iteration order."""
    rng = random.Random(seed)
    start = rng.choice([(9, 30), (10, 0), (12, 56), (14, 0), (16, 0)])
    clock = FakeClock(et(*DAY, *start))
    cfg = engine_settings(price={"trigger_pct": rng.choice([3, 4])})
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
    for poll in range(10):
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
    # Also compare each price-only delivery, so an extra interrupt
    # displacing an unrelated move from the hourly budget fails the test.
    wake = await engine.build_digest("wake")
    rows = {a.id: a for a in await engine.store.alerts()}
    pushes = [event.payload for event in await bus_events(engine, "alert")]
    result = {
        "pushes": [
            [p["kind"], p["tickers"][0], p["story_id"], p["reason"] if p["story_id"] else ""]
            for p in pushes
        ],
        "digest": sorted(
            [
                rows[item.alert_id].kind.value,
                item.ticker,
                item.story_id or "",
                item.headline if item.story_id else "",
            ]
            for item in wake.items
        ),
        "fired": {
            tk: [list(step) for step in sorted(engine.gates.ladders[tk].fired)] for tk in order
        },
    }
    await engine.stop()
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
    assert set(group["tickers"]) == {"MSFT", "NVDA"}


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


async def test_group_preserves_digest_selection_on_reversal():
    result = await random_headlines(198)
    [company] = [row for row in result["digest"] if row[2]]
    assert company[:2] == ["news_and_move", "MSFT"]
    assert company[3] == "Microsoft CEO resigns"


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
    else:
        assert not result["digest"]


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
    if climb:
        assert headline.move_pct == sign * 7.5
    else:
        assert headline.move_pct is None
    assert move.alert_id == group.id and "AAPL" in move.headline and move.move_pct == sign * 4.5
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


def without_duplicate(result, trigger=4):
    """All movers count toward group formation. Display an individual step only once."""
    rows = result["pushes"] + result["digest"]
    for group in rows:
        if group["kind"] != "market_wide":
            continue
        covered = {
            row["tickers"][0]
            for row in rows
            if row["ladder_level"] == trigger and row["direction"] == group["direction"]
        }
        original = group["tickers"]
        members = [t for t in original if t not in covered]
        if members == original:
            continue
        assert original[0] == members[0]
        group["tickers"] = members
        if "members" in group:
            group["members"] = members
        for field in ("reason", "headline", "one_line"):
            if field in group:
                group[field] = group[field].replace(", ".join(original), ", ".join(members))
    return result


async def differential(record, compare):
    baseline = json.loads(compare.read_text()) if compare else {}
    results = {}
    for seed in range(3000):
        key = f"random-{seed}"
        results[key] = await random_headlines(seed)
        if compare:
            assert results[key] == baseline[key], key
    for case in STEP_CASES:
        key = json.dumps(case)
        result = await steps(*case)
        results[key] = result
        if compare:
            assert without_duplicate(baseline[key], case[0]) == result, case
    for case in CASES:
        key = json.dumps(case)
        result = await outcome(*case)
        results[key] = result
        if compare:
            assert without_duplicate(baseline[key]) == result, case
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
