"""Compare every live alert write with main across multi-ticker news and restarts."""

import argparse
import asyncio
import json
import sqlite3
from contextlib import AsyncExitStack, ExitStack, contextmanager
from itertools import permutations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from pymongo.errors import ConnectionFailure

from newsengine.clock import FakeClock
from newsengine.models import Alert
from newsengine.store.durable import DurableStore
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import bus_events, et
from tests.unit.cluster.helpers import make_article
from tests.unit.engine.test_background_storage import running
from tests.unit.engine.test_group_parity import DAY, poll_group
from tests.unit.engine.test_storage_parity import delivery

START = et(*DAY, 10)
ORDER = ("NVDA", "MSFT", "AAPL")
BACKENDS = ("mongo", "durable")
FAULTS = ("fail", "cancel", "slow")
NEWS_MINUTE = {"price": 4, "critical": 2, "group": 5}


def reports(case, now):
    if case == "group":
        titles = (
            "Nvidia CEO resigns effective immediately",
            "Nvidia CEO steps down effective immediately",
        )
    else:
        target = "Nvidia" if case == "price" else "Microsoft"
        titles = (
            f"Oracle to acquire {target} for $400 billion",
            f"Oracle agrees to buy {target} for $400 billion",
        )
    ticker = "MSFT" if case == "critical" else "NVDA"
    return [
        make_article(title, ticker, now, outlet=outlet)
        for title, outlet in zip(titles, ("reuters", "bloomberg"), strict=True)
    ]


def quotes(case, sign, minute):
    if not minute:
        return dict.fromkeys(ORDER, 100)
    level = 4.5 if case == "group" else 5.5
    prices = dict.fromkeys(ORDER, 100 + sign * level)
    if case == "critical":
        prices["NVDA"] = 100 + sign * 3.5
    if case == "group" and minute >= 7:
        prices["AAPL"] = 100 + sign * 7.5
    return prices


class Writes:
    def __init__(self, clock, index, fault):
        self.clock = clock
        self.index = index
        self.fault = fault
        self.seen = []
        self.hit = False

    def instrument(self, write, insert, durable):
        async def wrap(*args, **kwargs):
            if durable:
                kind, tickers = args[0].kind.value, args[0].tickers
            else:
                row = args[0] if insert else args[1]["$set"]
                kind, tickers = row["kind"], row["tickers"]
            minute = int((self.clock.now() - START).total_seconds() // 60)
            self.seen.append([minute, "insert" if insert else "update", kind, list(tickers)])
            if len(self.seen) == self.index:
                self.hit = True
                if self.fault == "fail":
                    error = sqlite3.OperationalError if durable else ConnectionFailure
                    raise error("unaccepted write")
                if self.fault == "cancel":
                    asyncio.current_task().cancel()
                else:
                    self.clock.advance(5)
                await asyncio.sleep(0)
            return await write(*args, **kwargs)

        return wrap

    @contextmanager
    def intercept(self, store):
        durable = isinstance(store, DurableStore)
        target = store.hot if durable else store._coll("alerts")
        names = ("add_alert", "update_alert") if durable else ("insert_one", "update_one")
        with ExitStack() as stack:
            for name in names:
                intercept = self.instrument(getattr(target, name), name == names[0], durable)
                stack.enter_context(patch.object(target, name, intercept))
            yield


async def schedule(
    path,
    backend,
    case,
    order,
    sign,
    index=None,
    fault=None,
    restart=False,
    *,
    restart_after_update=False,
):
    clock = FakeClock(START)
    writes = Writes(clock, index, fault)
    args = (path, FakeMongo(), clock, backend, order, 4 if case == "group" else 3)
    async with AsyncExitStack() as stack:
        engine = await stack.enter_async_context(running(*args))
        # Each control enumerates writes in the 11-minute schedule. For
        # faults near its end, keep polling for three minutes after the hit.
        minute = 0
        end = 11
        while minute < end:
            if (case == "group" and minute == 3) or (restart_after_update and minute == 7):
                await stack.aclose()
                engine = await stack.enter_async_context(running(*args))
            before = writes.hit
            # The group restart case holds all prices flat after the update.
            prices = quotes(case, sign, min(minute, 6) if restart_after_update else minute)
            with writes.intercept(engine.store):
                if minute == NEWS_MINUTE[case]:
                    try:
                        await asyncio.create_task(engine.on_news(reports(case, clock.now())))
                    except (asyncio.CancelledError, sqlite3.OperationalError, ConnectionFailure):
                        if before or not writes.hit:
                            raise
                try:
                    await asyncio.create_task(poll_group(engine, clock, prices, 1))
                except (asyncio.CancelledError, sqlite3.OperationalError, ConnectionFailure):
                    if before or not writes.hit:
                        raise
                    clock.advance(60)
            minute += 1
            if writes.hit and not before:
                end = max(end, minute + 3)
            if restart and not before and writes.hit:
                await stack.aclose()
                engine = await stack.enter_async_context(running(*args))
        events = await bus_events(engine, "alert", "alert_deferred", "alert_updated")
        if index is not None:
            assert writes.hit, (index, writes.seen)
        result = []
        for event in events:
            payload = event.payload
            if payload["kind"] == "market_wide" and hasattr(engine, "_individual_pushes"):
                # Undo just O-71(f)'s display trim before comparing the full group.
                from newsengine.alerts.presentation import original_alert

                payload = original_alert(Alert.model_validate(payload)).model_dump(mode="json")
            result.append(delivery(event.type, event.ts.isoformat(), payload))
        return writes.seen, result


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("fault", ["fail", "cancel"])
@pytest.mark.parametrize("case", NEWS_MINUTE)
async def test_unaccepted_three_ticker_insert(tmp_path, backend, fault, case):
    order = ("MSFT", "AAPL", "NVDA") if case == "critical" else ORDER
    index = 6 if case == "group" else 1
    writes, events = await schedule(
        tmp_path / "db", backend, case, order, -1, index, fault, case == "critical"
    )
    expected = {
        "price": [3, "insert", "price_only", ["NVDA"]],
        "critical": [2, "insert", "critical_news", ["MSFT"]],
        "group": [5, "insert", "market_wide", ["MSFT", "AAPL", "NVDA"]],
    }
    assert writes[index - 1] == expected[case]
    timeline = [(kind, ts[11:19], row["tickers"], row["ladder_level"]) for kind, ts, row in events]
    if case == "price":
        assert timeline == [
            ("alert_updated", "15:04:00", ["NVDA"], 4),
            ("alert", "15:04:00", ["MSFT"], 4),
            ("alert_deferred", "15:04:00", ["AAPL"], 4),
        ]
    elif case == "critical":
        assert [row for row in timeline if row[2] == ["MSFT"]] == [
            ("alert_updated", "15:02:00", ["MSFT"], None)
        ]
    else:
        assert timeline == [
            ("alert", "15:05:00", ["NVDA"], 4),
            ("alert_updated", "15:06:00", ["MSFT", "AAPL", "NVDA"], None),
            ("alert", "15:09:00", ["AAPL"], 7),
        ]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("fault", ["fail", "cancel"])
async def test_group_update_before_restart_cannot_become_a_later_push(tmp_path, backend, fault):
    writes, events = await schedule(
        tmp_path / "db", backend, "group", ORDER, -1, 6, fault, restart_after_update=True
    )
    assert writes[5] == [5, "insert", "market_wide", ["MSFT", "AAPL", "NVDA"]]
    assert [(channel, ts[11:19], row["kind"]) for channel, ts, row in events] == [
        ("alert", "15:05:00", "news_and_move"),
        ("alert_updated", "15:06:00", "market_wide"),
    ]


async def differential(record, compare, case, backend):
    baseline = json.loads(compare.read_text()) if compare else {}
    results = {}
    differences = []
    count = 0
    for order, sign in product(permutations(ORDER), (-1, 1)):
        name = f"{case}-{backend}-{order}-{sign}"
        args = backend, case, order, sign
        with TemporaryDirectory() as directory:
            writes, control = await schedule(Path(directory) / "db", *args)
        results[name] = [writes, control]
        if compare:
            assert results[name] == baseline[name], name
        for index, fault, restart in product(range(1, len(writes) + 1), FAULTS, (False, True)):
            key = f"{name}-{index}-{fault}-{restart}"
            with TemporaryDirectory() as directory:
                actual, events = await schedule(
                    Path(directory) / "db", *args, index, fault, restart
                )
            assert actual[:index] == writes[:index], key
            results[key] = events
            if compare and events != baseline[key]:
                differences.append((key, writes[index - 1]))
            count += 1
        print(name, len(writes), count, flush=True)
    if record:
        record.write_text(json.dumps(results))
    else:
        assert results.keys() == baseline.keys()
        assert not differences, (len(differences), differences[:12])
    print(case, backend, count, "write faults", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--compare", type=Path)
    parser.add_argument("--case", choices=NEWS_MINUTE, required=True)
    parser.add_argument("--backend", choices=BACKENDS, required=True)
    args = parser.parse_args()
    asyncio.run(differential(args.record, args.compare, args.case, args.backend))
