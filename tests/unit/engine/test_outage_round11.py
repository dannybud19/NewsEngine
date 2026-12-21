"""Fix round 11 (PR #25 review of b38eb34): the reviewer's sequences, through
``Engine.start()`` with the real ``DurableStore`` and the one shared ``local.sqlite3``."""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import bson
import pytest

from newsengine.clock import FakeClock
from newsengine.models import IngestState
from newsengine.scoring.gates import ARMS_KEY, UNRECONCILED_ARM_BASE, AlertGates
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.fakes.fake_mongo import CODEC, FakeMongo
from tests.fakes.market import FakeMarket
from tests.unit.engine.test_outage_invariants import Watch, held
from tests.unit.engine.test_outage_merge import DAYS
from tests.unit.engine.test_outage_restart import MIN, Box, mongo_with_nvda_alert
from tests.unit.store.test_durable import remote_on

# first quote of each degraded start; the last one is the step that must be held
RISES = {
    "one_start": [7.5],
    "two_starts": [4.5, 7.5],
    "three_starts": [4.5, 7.5, 10.5],
    "five_starts": [3.5, 4.5, 7.5, 7.5, 10.5],
}


def rung(move: float) -> int:
    return max((r for r in (4, 7, 10) if abs(move) >= r), default=4)


def _first_quote_cases() -> list[Any]:
    """Every combination runs in ``make check-all``. The fast half has every number of
    starts with each direction and with and without the snapshot, in alternating weeks."""
    out = []
    for n, (starts, sign, snapshot) in enumerate(
        (st, sg, sn) for st in RISES for sg in (1, -1) for sn in (True, False)
    ):
        for d, day in enumerate(DAYS[1:]):
            marks = [] if (n + d) % 2 == 0 else [pytest.mark.slow]
            name = f"{starts}-{'up' if sign > 0 else 'down'}-{'snap' if snapshot else 'nosnap'}"
            out.append(pytest.param(day, snapshot, sign, starts, marks=marks, id=f"{name}-{d}"))
    return out


@pytest.mark.parametrize(("day", "snapshot", "sign", "starts"), _first_quote_cases())
async def test_r11_1_a_step_first_seen_on_a_first_quote_is_never_live(
    tmp_path: Path, day: datetime, snapshot: bool, sign: int, starts: str
) -> None:
    """Mongo is down from the first start and never answered: history is unknown. The
    move grows only while the engine is stopped, so each run sees its step for the first
    time on its first quote. That is never a crossing seen live, whatever lower step an
    earlier run held: nothing is pushed, and the hold goes up to the step. With and
    without the snapshot, both directions. Recovery without a row keeps the hold."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    at = day
    level = 0
    try:
        for move in RISES[starts]:
            market.set_move("NVDA", at, sign * move)
            await box.start()
            await clock.run_until(at + 4 * MIN)
            level = max(level, rung(move))
            assert await watch.check() == [], f"pushed on the first quote at {move}"
            assert await held(box) == {"NVDA": sign * level}
            await box.stop()
            if not snapshot:
                (box.state / SNAPSHOT_FILE).unlink()
            at = clock.now() + MIN
        market.set_move("NVDA", at, sign * RISES[starts][-1])
        await box.start()
        fake.down = False
        await clock.run_until(at + 6 * MIN)
        assert await watch.settled() == []
        assert await remote_on(fake).alerts() == []
        assert await held(box) == {"NVDA": sign * level}
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
@pytest.mark.parametrize("rise_at", [11, 15])
async def test_r11_1_rise_while_stopped_is_held_and_a_rise_seen_live_alerts(
    tmp_path: Path, day: datetime, rise_at: int
) -> None:
    """The reviewer's sequence. Mongo has a +7.5% NVDA alert of today. A start with
    nothing local and Mongo down sees +4.5% and holds the 4% step. Clean stop at minute
    10, both files kept, restart at minute 12 with Mongo still down.

    Rise at minute 11, while stopped: the first quote of the second run is already
    +7.5%, so the 7% step is held and Mongo ends with the one row it had. Rise at minute
    15, between two quotes of the second run: the accepted live alert, under a new id."""
    clock = FakeClock(day)
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 7.5)
    fake, original = await mongo_with_nvda_alert(clock, market)
    fake.down = True
    market.set_move("NVDA", day + 5 * MIN, 4.5)
    market.set_move("NVDA", day + rise_at * MIN, 7.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 10 * MIN)
        assert await watch.check() == [] and await held(box) == {"NVDA": 4}
        await box.stop()
        await clock.run_until(day + 12 * MIN)
        await box.start()  # both files kept
        await clock.run_until(day + 19 * MIN)
        live = rise_at > 12
        during = await watch.check()
        assert [p.payload["ladder_level"] for p in during] == ([7] if live else [])
        assert await held(box) == {"NVDA": 4 if live else 7}
        fake.down = False
        await clock.run_until(day + 27 * MIN)
        assert await watch.settled() == during
        stored = [a.id for a in await remote_on(fake).alerts()]
        assert original.id in stored and len(stored) == 1 + len(during)
        assert await held(box) == {}
    finally:
        await box.stop()


# --- Finding 2: state written by main, taken over by this version -----------------------

MAIN_STATE = Path(__file__).parents[2] / "fixtures" / "main_state"
MAIN_DAYS = {"mar16": DAYS[1], "oct28": DAYS[2]}
MAIN_SCENARIOS = sorted(p.name for p in MAIN_STATE.iterdir() if p.is_dir())


def shape(events: list[Any]) -> list[tuple[Any, ...]]:
    """What went out, without ids: this version dates and keys alerts on its own."""
    return [
        (
            e.payload["kind"],
            tuple(sorted(e.payload["tickers"])),
            e.payload.get("ladder_level"),
            e.payload.get("arm"),
        )
        for e in events
        if e.type in ("alert", "alert_deferred")
    ]


def main_shape(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (r["kind"], tuple(r["tickers"]), r["level"], r["arm"])
        for r in rows
        if r["type"] in ("alert", "alert_deferred")
    ]


# The one sequence where this version deliberately alerts differently from main. NVDA
# re-crosses while AAPL, MSFT and GOOGL still stand at +4.5%. Main opens a second
# market-wide interrupt naming all four, which repeats three delivered steps without a
# reset [D-24]. Here NVDA's crossing goes out alone, on the same re-arm counter.
#
# In ``member_joined_after_its_reset`` AAPL alerted alone, reset, and crossed again with
# NVDA and MSFT as a group. Main's row does not say AAPL's step is on counter 1, so main
# after its own restart sends the whole group again without a reset. Here the step is
# read on the counter AAPL's earlier row had reached, and nothing repeats.
MAIN_REPEATS: dict[str, list[tuple[Any, ...]]] = {
    "group_member_reset_late_join": [("price_only", ("NVDA",), 4, 1)],
    "member_joined_after_its_reset": [],
}


async def upgraded(
    tmp_path: Path, scenario: str, key: str, root: Path = MAIN_STATE
) -> tuple[Box, FakeMongo, FakeClock, FakeMarket, dict[str, Any]]:
    """The state directory and the Mongo documents exactly as main's code left them
    (``scripts/gen_main_state_fixtures.py``, run on a checkout of main), with the clock
    at the restart minute and the market as main last saw it."""
    source = root / scenario / key
    manifest = json.loads((source / "manifest.json").read_text())
    day = MAIN_DAYS[key]
    assert manifest["day"] == day.isoformat()
    shutil.copytree(source / "state", tmp_path / "state")
    fake = FakeMongo()
    for row in bson.decode_all((source / "mongo.bson").read_bytes(), codec_options=CODEC):
        fake.db()[row["collection"]].docs[row["doc"]["_id"]] = row["doc"]
    clock = FakeClock(day + manifest["restart_minute"] * MIN)
    market = FakeMarket(clock)
    for minute, ticker, pct in manifest["moves_on_main"] + manifest["moves_after_restart"]:
        market.set_move(ticker, day + minute * MIN, pct)
    return Box(tmp_path, fake, clock, market), fake, clock, market, manifest


def test_r11_2_the_fixture_is_main_state() -> None:
    """Every scenario exists for both DST weeks, was generated from one commit of main,
    and covers a group row with and without a member reset, a late join, and rows that
    were still in the outbox."""
    commits = set()
    for scenario in MAIN_SCENARIOS:
        for key in MAIN_DAYS:
            manifest = json.loads((MAIN_STATE / scenario / key / "manifest.json").read_text())
            commits.add(manifest["main_commit"])
            assert (MAIN_STATE / scenario / key / "state" / SNAPSHOT_FILE).is_file()
            assert (MAIN_STATE / scenario / key / "state" / "local.sqlite3").is_file()
    assert len(commits) == 1
    assert set(MAIN_SCENARIOS) == {
        "group",
        "group_member_reset",
        "group_late_join",
        "group_member_reset_late_join",
        "late_join_in_outbox",
        "member_reset_in_outbox",
        "group_stopped_early",
        "member_joined_after_its_reset",
    }


def _upgrade_cases() -> list[Any]:
    """Every combination runs in ``make check-all``. Fast: the reviewer's sequence in
    full, and every other scenario with and without the snapshot in alternating weeks."""
    out = []
    for scenario in MAIN_SCENARIOS:
        for n, lost in enumerate(["nothing", "snapshot"]):
            for d, key in enumerate(MAIN_DAYS):
                fast = scenario == "group_member_reset" or n == d
                marks = [] if fast else [pytest.mark.slow]
                out.append(pytest.param(scenario, lost, key, marks=marks))
    return out


@pytest.mark.parametrize(("scenario", "lost", "key"), _upgrade_cases())
async def test_r11_2_upgrade_from_main_alerts_as_main_would(
    tmp_path: Path, scenario: str, lost: str, key: str
) -> None:
    """The upgrade differential. Main ran, stopped cleanly at minute 17, and this version
    starts at minute 20 on main's snapshot, ``local.sqlite3`` and Mongo documents. What it
    then alerts (kind, tickers, step, re-arm counter) is what main itself alerts when it
    is restarted on the same state: nothing main delivered repeats, and a member whose
    reset main recorded alerts on its next crossing. Main's rows are all still in Mongo.
    The same with the snapshot lost."""
    box, fake, clock, _market, manifest = await upgraded(tmp_path, scenario, key)
    day = MAIN_DAYS[key]
    if lost == "snapshot":
        (box.state / SNAPSHOT_FILE).unlink()
    before = {d["_id"] for d in fake.db()["alerts"].docs.values()}
    await box.start()
    try:
        await clock.run_until(day + manifest["end_minute"] * MIN)
        events = await box.events()
        expected = MAIN_REPEATS.get(scenario, main_shape(manifest["main_after_restart"]))
        assert shape(events) == expected
        updates = [r for r in manifest["main_after_restart"] if r["type"] == "alert_updated"]
        assert len([e for e in events if e.type == "alert_updated"]) == len(updates)
        assert box.store.outbox_depth() == 0
        stored = {a.id for a in await remote_on(fake).alerts()}
        assert before <= stored
        assert set(manifest["main_alert_rows_at_end"]) & stored >= before
        rows = len(manifest["main_alert_rows_at_end"])  # no extra row
        if scenario in MAIN_REPEATS:
            rows = len(before) + len(expected)
        assert len(stored) == rows
        assert await held(box) == {}
    finally:
        await box.stop()


@pytest.mark.parametrize("key", list(MAIN_DAYS))
@pytest.mark.parametrize("scenario", ["group", "group_member_reset", "group_late_join"])
async def test_r11_2_upgrade_from_main_into_an_outage_holds_and_never_repeats(
    tmp_path: Path, scenario: str, key: str
) -> None:
    """Held moves on main's state. The upgrade starts with Mongo down and
    ``local.sqlite3`` lost, so only main's snapshot is left: history is unknown, and a
    move standing on the first quote is held, not pushed. No alert of main goes out
    again, and when Mongo is back its rows are untouched."""
    box, fake, clock, _market, manifest = await upgraded(tmp_path, scenario, key)
    day = MAIN_DAYS[key]
    box.lose_sqlite()
    rows = {d["_id"]: dict(d) for d in fake.db()["alerts"].docs.values()}
    fake.down = True
    await box.start()
    try:
        await clock.run_until(day + 23 * MIN)
        assert shape(await box.events()) == []
        standing = await held(box)
        fake.down = False
        await clock.run_until(day + 23 * MIN + 30 * MIN)
        sent = shape(await box.events())
        delivered = main_shape(manifest["main_before_stop"])
        assert not [s for s in sent if (s[0], s[1], s[2]) in {d[:3] for d in delivered}]
        after = {d["_id"]: dict(d) for d in fake.db()["alerts"].docs.values()}
        assert {k: after[k] for k in rows} == rows
        assert set(await held(box)) <= set(standing)
    finally:
        await box.stop()


@pytest.mark.parametrize("key", list(MAIN_DAYS))
@pytest.mark.parametrize("lost", ["nothing", "snapshot"])
async def test_r11_2_main_made_the_group_and_68e7717_went_on(
    tmp_path: Path, lost: str, key: str
) -> None:
    """The reviewer's second variant, on generated state: main makes the group and stops
    at minute 5; the code of ``68e7717`` handles NVDA's reset and GOOGL's late join and
    stops at minute 17 (``--take-over`` of the generator). This version starts on that.
    NVDA's reset is recorded with its date, and the snapshot has NVDA's step on the
    counter before it, so NVDA's next +4.5% crossing alerts once, on counter 1.

    With the snapshot lost the arm of the step is in no source and the join moved the
    row's last change past the reset: the member stays delivered and held, as ruled for
    such rows in round 9, and nothing repeats."""
    box, fake, clock, _market, manifest = await upgraded(
        tmp_path, "group_stopped_early", key, MAIN_STATE.with_name("main_state_then_68e7717")
    )
    assert manifest["taken_over_by_commit"].startswith("68e7717")
    day = MAIN_DAYS[key]
    if lost == "snapshot":
        (box.state / SNAPSHOT_FILE).unlink()
    before = {d["_id"] for d in fake.db()["alerts"].docs.values()}
    await box.start()
    try:
        await clock.run_until(day + manifest["end_minute"] * MIN)
        expected = [("price_only", ("NVDA",), 4, 1)] if lost == "nothing" else []
        assert shape(await box.events()) == expected
        stored = {a.id for a in await remote_on(fake).alerts()}
        assert before <= stored and len(stored) == len(before) + len(expected)
        assert box.store.outbox_depth() == 0
    finally:
        await box.stop()


# --- Finding 3: the lower hold ends at the same point in both recovery orders -----------


@pytest.mark.parametrize("day", DAYS[1:])
@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("recover_at", [5, 15])
async def test_r11_3_lower_hold_ends_with_the_higher_step_in_either_order(
    tmp_path: Path, day: datetime, sign: int, recover_at: int
) -> None:
    """Empty start, Mongo down, +4.5% on the first quote: held at 4. The move crosses 7%
    live at minute 10. Mongo is back at minute 5 (before the crossing) or at minute 15
    (after it). In both orders the hold is gone as soon as history is known and the 7%
    step is delivered, without a restart, and it is not back after one. A crossing on the
    other side leaves the hold in both orders."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 4.5)
    market.set_move("NVDA", day + 10 * MIN, sign * 7.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        for minute in sorted([recover_at, 9, 22]):
            await clock.run_until(day + minute * MIN)
            if minute == recover_at:
                fake.down = False
            if minute == 9:
                assert await held(box) == {"NVDA": 4}
        [push] = await watch.settled()
        assert push.payload["ladder_level"] == 7
        assert [a.id for a in await remote_on(fake).alerts()] == [push.payload["id"]]
        assert box.store.outbox_depth() == 0
        left = {} if sign > 0 else {"NVDA": 4}
        assert await held(box) == left
        await box.stop()
        await box.start()
        await clock.run_until(day + 26 * MIN)
        assert await watch.settled() == [push] and await held(box) == left
    finally:
        await box.stop()


def test_r11_2_only_a_record_of_main_counts_resets() -> None:
    """Main's ``gates:arms`` record has counters and no reset dates: each counter is a
    number of recorded resets. A record of this version dates its resets, and a counter
    raised for unknown history is a floor: neither is read as a count of resets."""
    day = DAYS[1].date()
    at = DAYS[1]

    def record(data: dict[str, Any]) -> IngestState:
        return IngestState(key=ARMS_KEY, last_success=at, cursor=json.dumps(data))

    read = AlertGates.counted_resets_from_record
    main = {"day": day.isoformat(), "arms": {"NVDA": 1, "aapl": 2}}
    assert read(record(main), day) == {"NVDA": 1, "AAPL": 2}
    assert read(record({**main, "resets": {}}), day) == {}
    floor = {"day": day.isoformat(), "arms": {"NVDA": UNRECONCILED_ARM_BASE, "AAPL": 1}}
    assert read(record(floor), day) == {"AAPL": 1}
    assert read(record({**main, "day": "2026-03-13"}), day) == {}
    assert read(None, day) == {} and read(record({"arms": 3}), day) == {}
