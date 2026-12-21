"""Generate ``tests/fixtures/main_state``: state written by the code of ``main``.

Run it from a checkout of ``main`` (not of this branch), so that every byte of the
snapshot, ``local.sqlite3`` and the Mongo documents comes from main's own code:

    git worktree add /tmp/main origin/main
    cd /tmp/main && PYTHONPATH=src:. uv run python <this repo>/scripts/gen_main_state_fixtures.py \\
        <this repo>/tests/fixtures/main_state

For every scenario and both DST mismatch days it runs main's engine (FakeClock, FakeMarket,
FakeMongo, DurableStore, one shared ``local.sqlite3``), stops it cleanly, and saves the
state directory and the Mongo documents. It then restarts main on a copy of that state,
plays the continuation and records what main alerts: the upgrade differential compares
this branch with that [PR #25 round 11].

A second mode continues one of those fixtures with an intermediate commit of this branch
(state that main began and an earlier version of this branch went on with):

    git worktree add /tmp/mid 68e7717
    cd /tmp/mid && PYTHONPATH=src:. uv run python <this repo>/scripts/gen_main_state_fixtures.py \\
        --take-over <this repo>/tests/fixtures/main_state/group_stopped_early \\
        <this repo>/tests/fixtures/main_state_then_68e7717
"""

from __future__ import annotations

import asyncio
import json
import random
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import bson
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, bus_events, engine_settings

from newsengine.bus.log import SqliteEventLog
from newsengine.clock import FakeClock
from newsengine.cluster.embedder import HashingEmbedder
from newsengine.engine.pipeline import Engine
from newsengine.localdb import LocalDB
from newsengine.store.durable import DurableStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore
from newsengine.summarise import FakeSummariser

MIN = timedelta(minutes=1)
DAYS = {
    "mar16": datetime(2026, 3, 16, 15, 0, tzinfo=UTC),
    "oct28": datetime(2026, 10, 28, 15, 0, tzinfo=UTC),
}
GROUP = ("NVDA", "AAPL", "MSFT")
TYPES = ("alert", "alert_deferred", "alert_updated")
STOP = 17  # minute of the clean stop on main
RESTART = 20  # minute of the next start, on main or on the upgraded code
END = 34

# name: (moves on main, minute Mongo goes down on main, continuation after the restart)
# a move is (minute, ticker, percent)
START = [(0, t, 4.5) for t in GROUP]
RESET = [(6, "NVDA", 0.0), (8, "NVDA", 3.5), (9, "AAPL", 0.0), (9, "MSFT", 0.0)]
SCENARIOS: dict[
    str, tuple[list[tuple[int, str, float]], int | None, list[tuple[int, str, float]]]
] = {
    # the group row alone: nothing may repeat, a member's 7% step is new
    "group": (START, None, [(24, "NVDA", 7.5)]),
    # the reviewer's sequence: NVDA's reset is known to main, its next crossing must alert
    "group_member_reset": (START + RESET, None, [(24, "NVDA", 4.5)]),
    "group_late_join": ([*START, (9, "GOOGL", 4.5)], None, [(24, "GOOGL", 7.5)]),
    "group_member_reset_late_join": (
        [*START, (6, "NVDA", 0.0), (8, "NVDA", 3.5), (9, "GOOGL", 4.5)],
        None,
        [(24, "NVDA", 4.5)],
    ),
    # Mongo goes down on main at the given minute: what follows waits in the outbox
    "late_join_in_outbox": ([*START, (9, "GOOGL", 4.5)], 7, [(24, "GOOGL", 7.5)]),
    "member_reset_in_outbox": (START + RESET, 5, [(24, "NVDA", 4.5)]),
    # AAPL alerts alone, resets, and crosses again together with the others: its step in
    # the group is on counter 1, which main's row does not say
    "member_joined_after_its_reset": (
        [(0, "AAPL", 4.5), (6, "AAPL", 0.0), (9, "AAPL", 4.5), (9, "NVDA", 4.5), (9, "MSFT", 4.5)],
        None,
        [(24, "AAPL", 4.6)],
    ),
    # main only makes the group and stops at minute 5: the reset and the late join are
    # handled by whatever code takes over
    "group_stopped_early": (
        START,
        None,
        [(6, "NVDA", 0.0), (8, "NVDA", 3.5), (9, "GOOGL", 4.5), (24, "NVDA", 4.5)],
    ),
}
# (minute of the clean stop on main, minute of the next start)
STOPS = {"group_stopped_early": (5, 5)}


def summary(events: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": e.type,
            "kind": e.payload.get("kind"),
            "tickers": sorted(e.payload.get("tickers") or []),
            "level": e.payload.get("ladder_level"),
            "arm": e.payload.get("arm"),
            "id": e.payload.get("id"),
        }
        for e in events
    ]


def dump_mongo(fake: FakeMongo) -> bytes:
    out = b""
    for name, coll in sorted(fake.db().collections.items()):
        for doc in coll.docs.values():
            out += bson.encode({"collection": name, "doc": doc})
    return out


def load_mongo(fake: FakeMongo, data: bytes) -> None:
    for row in bson.decode_all(data):
        doc = row["doc"]
        fake.db()[row["collection"]].docs[doc["_id"]] = doc


async def run(
    state: Path,
    fake: FakeMongo,
    clock: FakeClock,
    market: FakeMarket,
    until: datetime,
    *,
    down_at: datetime | None = None,
) -> list[Any]:
    db = LocalDB(state / "local.sqlite3")
    store = DurableStore(
        MongoStore("mongodb://fake", "newsengine", client_factory=fake),
        InMemoryStore(),
        db,
        clock,
        tickers=["NVDA", "AAPL"],
    )
    # as main's ``tests.fakes.market.make_engine``, plus the shared ``local.sqlite3``
    eng = Engine.build(
        engine_settings(),
        clock,
        store,
        transport=market.transport,
        summariser=FakeSummariser(clock=clock),
        embedder=HashingEmbedder(),
        event_log=SqliteEventLog(db),
        state_dir=state,
        localdb=db,
    )
    seen = len(await bus_events(eng, *TYPES))
    await eng.start()
    if down_at is not None:
        await clock.run_until(down_at)
        fake.down = True
    await clock.run_until(until)
    events = (await bus_events(eng, *TYPES))[seen:]
    await eng.stop()
    db.close()
    return events


async def build(out: Path, name: str, key: str) -> None:
    day = DAYS[key]
    moves, down, after = SCENARIOS[name]
    stop, restart = STOPS.get(name, (STOP, RESTART))
    random.seed(f"{name}/{key}")  # the poll jitter, so that a second run gives the same files
    target = out / name / key
    shutil.rmtree(target, ignore_errors=True)
    state = target / "state"
    state.mkdir(parents=True)
    clock = FakeClock(day)
    market = FakeMarket(clock)
    for minute, ticker, pct in moves:
        market.set_move(ticker, day + minute * MIN, pct)
    fake = FakeMongo()
    down_at = None if down is None else day + down * MIN
    before = await run(state, fake, clock, market, day + stop * MIN, down_at=down_at)
    for extra in state.glob("local.sqlite3-*"):
        raise SystemExit(f"SQLite was not closed cleanly: {extra}")
    fake.down = False
    mongo = dump_mongo(fake)
    (target / "mongo.bson").write_bytes(mongo)

    # what main itself does next, from a copy of exactly this state
    with tempfile.TemporaryDirectory() as tmp:
        again = Path(tmp) / "state"
        shutil.copytree(state, again)
        fake2 = FakeMongo()
        load_mongo(fake2, mongo)
        await clock.run_until(day + restart * MIN)
        for minute, ticker, pct in after:
            market.set_move(ticker, day + minute * MIN, pct)
        expected = await run(again, fake2, clock, market, day + END * MIN)
        rows = sorted(d["_id"] for d in fake2.db()["alerts"].docs.values())
    commit = subprocess.run(
        ["git", "rev-parse", "--short=7", "HEAD"], capture_output=True, text=True, check=True
    )
    manifest = {
        "generated_by": "scripts/gen_main_state_fixtures.py",
        "main_commit": commit.stdout.strip(),
        "day": day.isoformat(),
        "mongo_down_on_main_from_minute": down,
        "moves_on_main": moves,
        "stop_minute": stop,
        "restart_minute": restart,
        "end_minute": END,
        "moves_after_restart": after,
        "main_before_stop": summary(before),
        "main_after_restart": summary(expected),
        "main_alert_rows_at_end": rows,
    }
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


async def take_over(source: Path, out: Path, key: str) -> None:
    """Second mode, run from a checkout of an intermediate commit of this branch: start
    that code on a fixture main made, play its continuation up to minute 17, stop cleanly
    and save the state. The result is state that main began and that commit continued."""
    day = DAYS[key]
    made = json.loads((source / key / "manifest.json").read_text())
    target = out / source.name / key
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    state = target / "state"
    shutil.copytree(source / key / "state", state)
    fake = FakeMongo()
    load_mongo(fake, (source / key / "mongo.bson").read_bytes())
    clock = FakeClock(day + made["restart_minute"] * MIN)
    market = FakeMarket(clock)
    moves = made["moves_on_main"] + made["moves_after_restart"]
    for minute, ticker, pct in moves:
        if minute < STOP:
            market.set_move(ticker, day + minute * MIN, pct)
    random.seed(f"{source.name}/{key}/take-over")
    before = await run(state, fake, clock, market, day + STOP * MIN)
    (target / "mongo.bson").write_bytes(dump_mongo(fake))
    commit = subprocess.run(
        ["git", "rev-parse", "--short=7", "HEAD"], capture_output=True, text=True, check=True
    )
    manifest = {
        "generated_by": "scripts/gen_main_state_fixtures.py --take-over",
        "main_commit": made["main_commit"],
        "main_stop_minute": made["stop_minute"],
        "taken_over_by_commit": commit.stdout.strip(),
        "day": day.isoformat(),
        "moves_on_main": [m for m in moves if m[0] < STOP],
        "stop_minute": STOP,
        "restart_minute": RESTART,
        "end_minute": END,
        "moves_after_restart": [m for m in moves if m[0] >= STOP],
        "before_stop": summary(before),
    }
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


async def main(args: list[str]) -> None:
    if args[0] == "--take-over":  # --take-over <fixture of main> <output directory>
        for key in DAYS:
            await take_over(Path(args[1]), Path(args[2]), key)
            print("taken over", Path(args[1]).name, key)
        return
    for name in SCENARIOS:
        for key in DAYS:
            await build(Path(args[0]), name, key)
            print(name, key)


def check_code_is_here(*, main_branch: bool) -> None:
    """Refuse to write a fixture with any other code than the checkout it runs in."""
    import tests.fakes.market as fakes

    import newsengine

    here = Path.cwd().resolve()
    for mod in (newsengine, fakes):
        assert mod.__file__ is not None
        if here not in Path(mod.__file__).resolve().parents:
            raise SystemExit(f"{mod.__name__} is not imported from {here}: {mod.__file__}")
    branch = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "HEAD", "origin/main"], capture_output=True
    )
    if main_branch and branch.returncode != 0:
        raise SystemExit("this checkout is not a commit of origin/main")


if __name__ == "__main__":
    check_code_is_here(main_branch=sys.argv[1] != "--take-over")
    asyncio.run(main(sys.argv[1:]))
