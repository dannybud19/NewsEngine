"""Fix round 8 (PR #25 review of eb13db5): the reviewer's five sequences, through
``Engine.start()`` with the real ``DurableStore`` and the one shared ``local.sqlite3``."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.store import durable as durable_mod
from newsengine.store.snapshot import SNAPSHOT_FILE
from tests.fakes.fake_mongo import FakeMongo
from tests.fakes.market import FakeMarket, FakeNews
from tests.unit.engine.test_outage_invariants import Watch
from tests.unit.engine.test_outage_merge import DAYS, new_alerts
from tests.unit.engine.test_outage_restart import MIN, Box
from tests.unit.store.test_durable import NOW, alert, durable, remote_on

SEC = timedelta(seconds=1)


class ScriptedMarket(FakeMarket):
    """Quotes can fail for every ticker until ``back``, and can carry a fixed date."""

    back: datetime | None = None
    stamp: datetime | None = None  # the provider's own time on every quote, when set

    def handle(self, request: httpx.Request) -> httpx.Response:
        failing = self.back is not None and self.clock.now() < self.back
        if failing and request.url.path.endswith(("/quote", "/snapshots")):
            return httpx.Response(503, json={"error": "scripted outage"})
        return super().handle(request)

    def _finnhub_quote(self, sym: str, now: datetime) -> dict[str, Any]:
        return super()._finnhub_quote(sym, now) | (
            {"t": int(self.stamp.timestamp())} if self.stamp else {}
        )

    def _alpaca_snap(self, sym: str, now: datetime) -> dict[str, Any]:
        out = super()._alpaca_snap(sym, now)
        if self.stamp:
            out["latestTrade"]["t"] = self.stamp.isoformat().replace("+00:00", "Z")
        return out


async def until_pushed(box: Box, watch: Watch, count: int, limit: datetime) -> list[Any]:
    """Run until ``count`` alerts are out, then let their Mongo rows settle before the
    first look: a row is written, then given its sequence number."""
    while len(new_alerts(await box.events())) < count:
        assert box.clock.now() < limit, f"fewer than {count} alerts by {limit}"
        await box.clock.run_until(box.clock.now() + SEC)
    await box.clock.run_until(box.clock.now() + 3 * SEC)
    return await watch.check()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_r8_1_snapshot_between_two_steps(tmp_path: Path, day: datetime) -> None:
    """The periodic snapshot was written after the 4% alert and before the 7% one; the
    run then dies, SQLite is lost and Mongo is down. The standing 7% move is not pushed
    again when it eases to +4.5% and returns, and recovery leaves its Mongo row alone."""
    clock = FakeClock(day)
    fake = FakeMongo()
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 4.5)
    market.set_move("NVDA", day + 5 * MIN, 7.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await until_pushed(box, watch, 1, day + 5 * MIN)
        await box.eng.save_snapshot()
        shutil.copy(box.state / SNAPSHOT_FILE, tmp_path / "between.json")
        await until_pushed(box, watch, 2, day + 9 * MIN)
        first = await watch.settled()
        assert [p.payload["ladder_level"] for p in first] == [4, 7]
        await box.stop(crash=True)
        shutil.copy(tmp_path / "between.json", box.state / SNAPSHOT_FILE)
        box.lose_sqlite()
        fake.down = True
        again = clock.now()
        market.set_move("NVDA", again, 4.5)
        market.set_move("NVDA", again + 5 * MIN, 7.8)
        await box.start()
        await clock.run_until(again + 10 * MIN)
        # No id twice and no Mongo row rewritten (``Watch``). The engine restarted without
        # the 7% alert in any local source, so it holds the first quote at the 4% step
        # [D-24]. The rise to +7.8% is a higher step crossed live: by the owner's ruling
        # of round 10 it always alerts, once, under an id of its own, accepting that it
        # repeats the 7% alert sent before the loss (round 9 expected it held).
        during = await watch.check()
        assert during[:2] == first and len(during) == 3
        assert (await box.eng.health())["held_moves"] == {"NVDA": 4}
        fake.down = False
        await clock.run_until(again + 16 * MIN)
        pushes = await watch.settled()
        assert pushes == during
        assert pushes[2].payload["ladder_level"] == 7
        assert pushes[2].payload["id"] not in {p.payload["id"] for p in first}
        assert len(await remote_on(fake).alerts()) == 3
        assert (await box.eng.health())["held_moves"] == {}
    finally:
        await box.stop()


@pytest.mark.parametrize("recover", [18, 8, None])
async def test_r8_2_market_wide_once(tmp_path: Path, recover: int | None) -> None:
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    for sym in ("NVDA", "AAPL", "MSFT"):
        market.set_move(sym, day, 0.0)
        market.set_move(sym, day + 4 * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        if recover:
            await clock.run_until(day + recover * MIN)
            fake.down = False
        await clock.run_until(day + 30 * MIN)
        pushes = await watch.check()
        assert [p.payload["kind"] for p in pushes] == ["market_wide"]
    finally:
        await box.stop()


@pytest.mark.parametrize("day", DAYS[1:])
async def test_r8_3_recovery_before_first_quote(tmp_path: Path, day: datetime) -> None:
    """Mongo answers at minute 2, the first quote succeeds at minute 8 and shows a +7.5%
    move that began at minute 7: history is known by then, so it alerts."""
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = ScriptedMarket(clock)
    market.back = day + 8 * MIN
    market.set_move("NVDA", day, 0.0)
    market.set_move("NVDA", day + 7 * MIN, 7.5)
    market.set_move("NVDA", day + 16 * MIN, 0.0)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 2 * MIN)
        fake.down = False
        await clock.run_until(day + 6 * MIN)
        assert (await box.eng.health())["held_moves"] == {}
        await clock.run_until(day + 21 * MIN)
        [push] = await watch.settled()
        assert push.payload["ladder_level"] == 7
    finally:
        await box.stop()


@pytest.mark.parametrize("dated", ["at_the_alert", "live"])
async def test_r8_4_reset_dated_at_the_alert(tmp_path: Path, dated: str) -> None:
    day = DAYS[1] + timedelta(microseconds=55904)
    clock = FakeClock(day)
    fake = FakeMongo()
    market = ScriptedMarket(clock)
    market.set_move("NVDA", day, 7.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        [push] = await until_pushed(box, watch, 1, day + 5 * MIN)
        made = datetime.fromisoformat(push.payload["created_at"])
        assert made.microsecond == 0  # the providers date quotes to the second
        await clock.run_until(made + 4 * SEC)
        await box.stop()
        if dated == "at_the_alert":
            market.stamp = made
        market.set_move("NVDA", clock.now(), 0.0)
        await box.start()
        await clock.run_until(made + 60 * SEC)
        market.stamp = None
        market.set_move("NVDA", clock.now(), 7.5)
        await clock.run_until(clock.now() + 6 * MIN)
        assert len(await watch.settled()) == (1 if dated == "at_the_alert" else 2)
    finally:
        await box.stop()


def old_cache(db: LocalDB, n: int) -> None:
    """``n`` delivered alerts from before the hot window, in a cache written by the
    previous version (no ``queued`` mark on any row)."""
    for i in range(n):
        a = alert(i, created_at=NOW - timedelta(hours=80, seconds=i))
        db.execute_sync(
            "INSERT INTO recent_alerts (id, created, doc) VALUES (?, ?, ?)",
            (a.id, a.created_at.isoformat(), a.model_dump_json()),
        )


async def test_r8_5_old_cache_rows_all_reach_mongo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One more cached alert than a batch holds: every one reaches Mongo before any
    leaves the cache (the reviewer's 100,001 rows, with the limits scaled down)."""
    monkeypatch.setattr(durable_mod, "WARM_LIMIT", 100)
    monkeypatch.setattr(durable_mod, "QUEUE_PAGE", 40, raising=False)
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "local.sqlite3")
    n = 101
    old_cache(db, n)
    fake = FakeMongo()
    store, _ = durable(fake, db, clock)
    await store.init()
    for _ in range(4):
        await store.drain()
        store._maybe_evict()
        clock.advance(16 * 60)
    assert store.dead == 0 and store.outbox_depth() == 0
    assert len(await remote_on(fake).alerts(limit=10 * n)) == n
    assert db.fetch_sync("SELECT count(*) FROM recent_alerts") == [(0,)]
    db.close()


async def test_r8_5_eviction_waits_for_unqueued_rows(tmp_path: Path) -> None:
    """A cached alert that nothing has queued for Mongo stops eviction on its own: it
    stays in the cache and in the hot store."""
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "local.sqlite3")
    fake = FakeMongo()
    store, _ = durable(fake, db, clock)
    await store.init()
    await store.drain()
    old_cache(db, 3)
    found = alert(7, created_at=NOW - timedelta(hours=90))  # e.g. from a snapshot
    await store.hot.restore_alert(found)
    store.cache_alerts([found.id])
    store._maybe_evict()
    assert db.fetch_sync("SELECT count(*) FROM recent_alerts") == [(4,)]
    assert store.hot.alert_by_id(found.id) is not None
    db.close()


async def test_r8_5_trim_keeps_rows_not_handed_to_mongo(tmp_path: Path) -> None:
    """Trimming the cache drops only rows marked as handed to Mongo, whoever calls it."""
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "local.sqlite3")
    old_cache(db, 3)
    db.execute_sync("UPDATE recent_alerts SET queued = 1 WHERE id = ?", (alert(0).id,))
    store, _ = durable(FakeMongo(), db, clock)
    store._trim_alert_cache(NOW)
    assert db.fetch_sync("SELECT count(*), sum(queued) FROM recent_alerts") == [(2, 0)]
    db.close()


async def test_r8_5_start_loads_only_the_hot_window(tmp_path: Path) -> None:
    """The local start reads the alerts of the hot window, not the whole cache [D-02]."""
    clock = FakeClock(NOW)
    db = LocalDB(tmp_path / "local.sqlite3")
    old_cache(db, 50)
    recent = alert(1000, created_at=NOW - timedelta(hours=1))
    db.execute_sync(
        "INSERT INTO recent_alerts (id, created, doc) VALUES (?, ?, ?)",
        (recent.id, recent.created_at.isoformat(), recent.model_dump_json()),
    )
    fake = FakeMongo()
    fake.down = True
    store, _ = durable(fake, db, clock)
    await store.init_local()
    assert [a.id for a in await store.hot.alerts(limit=1000)] == [recent.id]
    assert db.fetch_sync("SELECT count(*) FROM recent_alerts") == [(51,)]
    db.close()


async def test_r8_1_update_never_rewrites_an_alert_made_again(tmp_path: Path) -> None:
    """Rule (ii) at the store: an engine that lost its history makes a delivered alert
    again under the same id. Its update leaves the Mongo row as delivered, and an update
    of the very same alert still goes through."""
    fake = FakeMongo()
    remote = remote_on(fake)
    first = alert(1, created_at=NOW + timedelta(microseconds=589465))
    await remote.add_alert(first)
    again = alert(1, created_at=NOW + MIN, seq=9)
    again.reason = "made again"
    await remote.update_alert(again)
    [stored] = await remote.alerts()
    assert stored.reason == first.reason and stored.seq == first.seq
    assert stored.created_at == first.created_at.replace(microsecond=589000)
    same = first.model_copy(update={"seq": 4})
    await remote.update_alert(same)
    assert [a.seq for a in await remote.alerts()] == [4]
    with pytest.raises(KeyError):
        await remote.update_alert(alert(2))


GROUP = ("NVDA", "AAPL", "MSFT")


def kinds(pushes: list[Any]) -> list[str]:
    return [p.payload["kind"] for p in pushes]


async def test_r8_2_group_member_on_a_later_arm_survives_a_lost_snapshot(tmp_path: Path) -> None:
    """NVDA alerts alone, resets, then joins a market-wide alert on its second arm. The
    stored row does not say which arm each member was on: after a restart without the
    snapshot the member's step is still in force, so NVDA does not alert again."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 4.5)
    market.set_move("NVDA", day + 6 * MIN, 0.0)
    for sym in GROUP:
        market.set_move(sym, day + 12 * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 20 * MIN)
        first = await watch.settled()
        assert kinds(first)[1:] == ["market_wide"] and len(first) == 2
        await box.stop()
        (box.state / SNAPSHOT_FILE).unlink()
        await box.start()
        await clock.run_until(day + 45 * MIN)
        assert await watch.settled() == first
    finally:
        await box.stop()


@pytest.mark.parametrize("lost", [False, True])
async def test_r8_2_reset_after_a_group_alert_survives_losing_both_files(
    tmp_path: Path, lost: bool
) -> None:
    """NVDA resets after a market-wide alert, then both local files are lost. The reset
    date kept with the arm record in Mongo says the member's step has ended, so a new
    +4.5% NVDA move alerts, exactly as it does without the loss."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    market = FakeMarket(clock)
    for sym in GROUP:
        market.set_move(sym, day, 0.0)
        market.set_move(sym, day + 4 * MIN, 4.5)
    market.set_move("NVDA", day + 16 * MIN, 0.0)
    market.set_move("NVDA", day + 24 * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 20 * MIN)
        assert kinds(await watch.settled()) == ["market_wide"]
        if lost:
            await box.stop()
            (box.state / SNAPSHOT_FILE).unlink()
            box.lose_sqlite()
            await box.start()
        await clock.run_until(day + 32 * MIN)
        pushes = await watch.settled()
        # AAPL and MSFT still stand at +4.5%: they are not members of a new group
        assert len(pushes) == 2 and pushes[1].payload["tickers"] == ["NVDA"]
    finally:
        await box.stop()


async def test_r8_2_late_group_member_is_not_reset_by_an_older_quote(tmp_path: Path) -> None:
    """GOOGL sits at 0% while the group forms and joins it five minutes later. Its step
    is dated by the join, so the earlier 0% quotes are no reset when Mongo returns."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    for sym in (*GROUP, "GOOGL"):
        market.set_move(sym, day, 0.0)
        market.set_move(sym, day + (9 if sym == "GOOGL" else 4) * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 18 * MIN)
        fake.down = False
        await clock.run_until(day + 40 * MIN)
        assert kinds(await watch.settled()) == ["market_wide"]
    finally:
        await box.stop()


@pytest.mark.parametrize("recover_s", [None, 270, 330])
async def test_r8_2_recovery_while_a_group_forms(tmp_path: Path, recover_s: int | None) -> None:
    """The three stocks cross a minute apart. Mongo returning between two crossings does
    not make the engine forget the ones it saw: the outcome is the same as without."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    for i, sym in enumerate(GROUP):
        market.set_move(sym, day, 0.0)
        market.set_move(sym, day + (4 + i) * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        if recover_s:
            await clock.run_until(day + recover_s * SEC)
            fake.down = False
        await clock.run_until(day + 30 * MIN)
        assert kinds(await watch.check()) == ["market_wide"]
    finally:
        await box.stop()


async def test_r8_2_news_alert_of_an_earlier_day_reaches_mongo(tmp_path: Path) -> None:
    """A news alert made during an outage survives only in the snapshot (SQLite is lost)
    and the engine restarts the next day: it is still queued for Mongo."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    market.set_move("NVDA", day, 0.2)
    market.set_move("NVDA", day + 4 * MIN, -2.4)
    for src, host, title in (
        ("Reuters", "reuters.com", "Nvidia preliminary quarterly revenue misses estimates"),
        ("Bloomberg", "bloomberg.com", "Nvidia says quarterly revenue came in below estimates"),
        ("CNBC", "cnbc.com", "Nvidia preliminary earnings miss analyst estimates"),
    ):
        url = f"https://www.{host}/nv/"
        market.add_news(FakeNews("NVDA", day + 3.5 * MIN, title, url, src, "Miss."))
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        [push] = await until_pushed(box, watch, 1, day + 12 * MIN)
        await box.stop()
        box.lose_sqlite()
        clock.advance(24 * 3600)
        market.set_move("NVDA", clock.now(), 0.0)
        await box.start()
        fake.down = False
        await clock.run_until(clock.now() + 5 * MIN)
        assert push.payload["id"] in {a.id for a in await remote_on(fake).alerts(limit=100)}
    finally:
        await box.stop()


@pytest.mark.parametrize("recover", [None, 12])
async def test_r8_2_recovery_keeps_the_peer_crossing_times(
    tmp_path: Path, recover: int | None
) -> None:
    """NVDA and AAPL rise to +3.5% (no alert) at minute 4, MSFT crosses 4% at minute 15:
    too late for a group. A recovery in between does not date their rise afresh."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = True
    market = FakeMarket(clock)
    for sym in GROUP:
        market.set_move(sym, day, 0.0)
    market.set_move("NVDA", day + 4 * MIN, 3.5)
    market.set_move("AAPL", day + 4 * MIN, 3.5)
    market.set_move("MSFT", day + 15 * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        if recover:
            await clock.run_until(day + recover * MIN)
            fake.down = False
        await clock.run_until(day + 30 * MIN)
        assert kinds(await watch.check()) == ["price_only"]
    finally:
        await box.stop()


@pytest.mark.parametrize("how", ["none", "recovery", "stop", "no_snapshot"])
async def test_r8_2_member_reset_before_a_late_join_still_counts(tmp_path: Path, how: str) -> None:
    """NVDA resets at minute 8 and is back over 3% when GOOGL joins the group after minute
    12 (which changes the alert). NVDA's reset stays a reset whatever happens next: its new
    move alerts."""
    day = DAYS[1]
    clock = FakeClock(day)
    fake = FakeMongo()
    fake.down = how == "recovery"
    market = FakeMarket(clock)
    for sym in (*GROUP, "GOOGL"):
        market.set_move(sym, day, 0.0)
        market.set_move(sym, day + (12 if sym == "GOOGL" else 4) * MIN, 4.5)
    market.set_move("NVDA", day + 8 * MIN, 0.0)
    market.set_move("NVDA", day + 11 * MIN, 3.5)  # no quote under 3% after GOOGL joins
    market.set_move("NVDA", day + 24 * MIN, 4.5)
    box = Box(tmp_path, fake, clock, market)
    watch = Watch(box, fake)
    await box.start()
    try:
        await clock.run_until(day + 16 * MIN)
        fake.down = False
        if how in ("stop", "no_snapshot"):
            await box.stop()
            if how == "no_snapshot":
                (box.state / SNAPSHOT_FILE).unlink()
            await box.start()
        await clock.run_until(day + 34 * MIN)
        pushes = await watch.settled()
        assert kinds(pushes) == ["market_wide", "price_only"]
        assert pushes[1].payload["tickers"] == ["NVDA"]
        group = next(a for a in await remote_on(fake).alerts() if a.kind == "market_wide")
        assert "GOOGL" in (group.members or group.tickers)
        assert group.updated_at > group.created_at + 2 * MIN
    finally:
        await box.stop()
