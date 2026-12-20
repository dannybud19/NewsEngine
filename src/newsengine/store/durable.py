"""DurableStore: a hot in-memory window plus a SQLite write-ahead outbox in front of Mongo
(ARCH 14.2, 14.3) [O-25, D-02, D-05].

```
 engine write --> hot InMemoryStore (answers at once)
              +-> SQLite outbox row (WAL, survives a crash)      drainer task --> MongoStore
 engine read  --> hot window (last ``hot_window_h`` hours), Mongo only for older history
```

Rules:
- A write never awaits Mongo: it lands in the hot store and one SQLite row, then the drainer
  replays rows in order. ``add_alert`` dedupe is decided by the hot store [O-25].
- Every remote write is idempotent (upserts by ``_id``, unique dedupe keys, ``$min`` marks,
  tier-filtered compaction, tick reads dedupe by (ts, source)), so replaying a row twice
  after a crash between "written" and "deleted" changes nothing.
- ``mode`` is ``mongo`` or ``mongo_degraded``. A connection failure (``ConnectionFailure``,
  ``OSError``, a timeout) flips it to degraded with one ``store_degraded`` status event; the
  first successful drain or ping after that flips it back with one ``store_recovered``.
- A row Mongo refuses for any other reason (validation, a bug) goes to ``outbox_dead`` so
  one bad row can never block the queue; ``status()`` counts them.
- Reads that reach back past the hot window go to Mongo with a timeout and are merged with
  the hot rows (hot wins); while degraded they are answered from the hot store alone.
- On start, ``init()`` loads the window from Mongo into the hot store, then re-applies the
  outbox rows left by the previous run (they are newer than what Mongo has).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, TypeVar

from pymongo.errors import ConnectionFailure, DuplicateKeyError, PyMongoError

from newsengine.clock import Clock
from newsengine.localdb import LocalDB
from newsengine.logging import get_logger
from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    Digest,
    IngestState,
    LatestPrice,
    PriceBar,
    PriceTick,
    Story,
    Tier,
)
from newsengine.store.base import AlertKeyConflict, Store
from newsengine.store.ingest import (
    FUTURE_REJECTS_KEY,
    dump_rejects,
    merge_rejects,
    parse_rejects,
    prune_rejects,
)
from newsengine.store.memory import InMemoryStore, _alert_order

log = get_logger(__name__)

T = TypeVar("T")
StatusCallback = Callable[[str, dict[str, Any]], None]
OUTAGE_ERRORS: Final = (ConnectionFailure, OSError, TimeoutError)
# server answers that are about the whole cluster or user, not one document: pause and keep
# the rows (auth failed or revoked, Atlas space quota, shutting down, not primary)
SYSTEMIC_CODES: Final[frozenset[int]] = frozenset(
    {6, 7, 11, 13, 18, 89, 91, 189, 8000, 10107, 11600, 11602, 13435, 13436}
)
SYSTEMIC_TEXT: Final[tuple[str, ...]] = (
    "not authorized",
    "authentication failed",
    "space quota",
    "quota exceeded",
)
DEAD_RUN_PAUSE: Final[int] = 3  # this many dead letters in a row look systemic: pause
WINDOW_SLACK: Final = timedelta(hours=1)  # reads this far past the window still use hot
EVICT_SLACK: Final = timedelta(hours=2)  # hot keeps this much more than the window
EVICT_EVERY: Final = timedelta(minutes=15)
WARM_LIMIT: Final[int] = 100_000
# Local (SQLite kv) copy of every alert dedupe key, so a restart knows the keys before Mongo
# answers, or without it. A story lives at most a few days and every other key names its
# session day, so a month is far more than any key can still matter.
ALERT_KEY_PREFIX: Final = "alertkey:"
GROUP_PREFIX: Final = "alertgroup:"
ALERT_KEY_KEEP: Final = timedelta(days=30)
INSERT_OUTBOX: Final = "INSERT INTO outbox (collection, op, doc, created) VALUES (?, ?, ?, ?)"


def is_systemic(exc: BaseException) -> bool:
    """An outage, or a server error that would refuse every row (so rows must stay queued)."""
    if isinstance(exc, OUTAGE_ERRORS):
        return True
    if isinstance(exc, DuplicateKeyError) or not isinstance(exc, PyMongoError):
        return False
    code = getattr(exc, "code", None)
    if code in SYSTEMIC_CODES:
        return True
    text = str(exc).lower()
    return any(t in text for t in SYSTEMIC_TEXT)


class _Pause(Exception):
    """Stop draining and keep the current row (a systemic refusal)."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.cause = cause


def requeue_dead(localdb: LocalDB) -> int:
    """``db replay-dead``: move every dead-lettered row back to the end of the outbox, in
    its original order, so the drainer tries it again (after Danny fixed the cause)."""
    rows = localdb.fetch_sync(
        "SELECT id, collection, op, doc, created FROM outbox_dead ORDER BY id"
    )
    for row_id, collection, op, doc, created in rows:
        localdb.execute_sync(
            "INSERT INTO outbox (collection, op, doc, created) VALUES (?, ?, ?, ?)",
            (collection, op, doc, created),
        )
        localdb.execute_sync("DELETE FROM outbox_dead WHERE id = ?", (row_id,))
    return len(rows)


class StoreMode(StrEnum):
    MONGO = "mongo"
    DEGRADED = "mongo_degraded"


# ---------------------------------------------------------------- outbox encoding
def _enc(value: Any) -> Any:
    """JSON-safe, with datetimes tagged so they come back as datetimes."""
    if isinstance(value, datetime):
        return {"$dt": value.isoformat()}
    if isinstance(value, date):
        return {"$d": value.isoformat()}
    if isinstance(value, Mapping):
        return {str(k): _enc(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_enc(v) for v in value]
    return value


def _dec(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$dt"}:
            return datetime.fromisoformat(value["$dt"])
        if set(value) == {"$d"}:
            return date.fromisoformat(value["$d"])
        return {k: _dec(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dec(v) for v in value]
    return value


# op name -> (collection label, model for a single-model op)
_MODEL_OPS: Final[dict[str, tuple[str, type[Any]]]] = {
    "set_latest": ("latest_prices", LatestPrice),
    "upsert_article": ("articles", Article),
    "upsert_story": ("stories", Story),
    "add_alert": ("alerts", Alert),
    "update_alert": ("alerts", Alert),
    "add_digest": ("digests", Digest),
    "set_ingest_state": ("ingest_state", IngestState),
}


class DurableStore:
    """``Store`` that never blocks on Mongo. ``run()`` is the drainer (a supervised child)."""

    def __init__(
        self,
        remote: Store,
        hot: InMemoryStore,
        localdb: LocalDB,
        clock: Clock,
        hot_window_h: float = 72,
        *,
        tickers: Sequence[str] = (),
        on_status: StatusCallback | None = None,
        remote_timeout_s: float = 5.0,
        init_timeout_s: float = 60.0,
        batch: int = 200,
        idle_s: float = 30.0,
        backoff_max_s: float = 60.0,
    ) -> None:
        self.remote = remote
        self.hot = hot
        self.localdb = localdb
        self.clock = clock
        self.hot_window = timedelta(hours=hot_window_h)
        self.tickers = list(tickers)
        self.on_status = on_status
        self.remote_timeout_s = remote_timeout_s  # one hot-path call (drain row, read)
        self.init_timeout_s = init_timeout_s  # connect: index check + window warm-up
        self.batch = batch
        self.idle_s = idle_s
        self.backoff_max_s = backoff_max_s
        self.mode = StoreMode.MONGO
        self.degraded_since: datetime | None = None
        self.last_error: str | None = None
        self.drained = 0
        self.dead = 0
        self._remote_ready = False
        self._warmed = False  # latest prices and ingest states fully loaded into hot
        self._closed = False
        self._backoff = 1.0
        self._last_evict: datetime | None = None
        self._wake: Any = None  # asyncio.Event, created inside the loop
        self._drain_lock = asyncio.Lock()
        self.recovery = localdb.recovery
        self._reject_lock = asyncio.Lock()
        self._reject_writer: asyncio.Task[None] | None = None
        self._next_rejects: IngestState | None = None
        # Health reads must never wait on the recovery writer.
        self._pending_rejects = 0

    # ================================================================ status
    def outbox_depth(self) -> int:
        return (
            int(self.localdb.fetch_sync("SELECT COUNT(*) FROM outbox")[0][0])
            + self._pending_rejects
            + int(self._next_rejects is not None)
        )

    def dead_letters(self) -> int:
        return int(self.localdb.fetch_sync("SELECT COUNT(*) FROM outbox_dead")[0][0])

    def status(self) -> dict[str, Any]:
        """For ``/health``: mode, queue depth and the last remote error (never the URI)."""
        return {
            "mode": self.mode.value,
            "ok": self.mode is StoreMode.MONGO,
            "outbox_depth": self.outbox_depth(),
            "dead_letters": self.dead_letters(),
            "degraded_since": self.degraded_since,
            "last_error": self.last_error,
            "drained": self.drained,
        }

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self.on_status is not None:
            try:
                self.on_status(kind, payload)
            except Exception as exc:  # a status hook never breaks the store
                log.warning("store.status_hook_failed", error=type(exc).__name__)

    def _degrade(self, exc: BaseException) -> None:
        self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        if self.mode is StoreMode.DEGRADED:
            return
        self.mode = StoreMode.DEGRADED
        self.degraded_since = self.clock.now()
        log.warning("store.degraded", error=self.last_error, outbox=self.outbox_depth())
        self._emit(
            "store_degraded",
            {
                "mode": self.mode.value,
                "error": self.last_error,
                "outbox_depth": self.outbox_depth(),
            },
        )

    def _recover(self) -> None:
        self._backoff = 1.0
        if self.mode is StoreMode.MONGO:
            return
        since = self.degraded_since
        down_s = (self.clock.now() - since).total_seconds() if since is not None else 0.0
        self.mode = StoreMode.MONGO
        self.degraded_since = None
        log.info("store.recovered", down_s=round(down_s, 1), drained=self.drained)
        self._emit(
            "store_recovered",
            {"mode": self.mode.value, "down_s": round(down_s, 1), "drained": self.drained},
        )

    async def _call(self, aw: Awaitable[T]) -> T:
        return await self.clock.wait_for(aw, self.remote_timeout_s)

    # ================================================================ lifecycle
    async def init(self) -> None:
        """Hot store up at once; then (bounded by ``init_timeout_s``) Mongo's read-only index
        check and the window warm-up; then the previous run's pending outbox rows on top.
        Any Mongo trouble here (down, timeout, Unauthorized, a bad document) only means
        starting degraded with a status event; the drainer retries the connect with backoff
        until the warm-up succeeds (O-25). Engine.start never fails because of Mongo."""
        await self.hot.init()
        await self._prune_alert_keys(load=True)
        cached = await self._cached(FUTURE_REJECTS_KEY)
        if cached:
            try:
                state = IngestState.model_validate_json(cached)
            except ValueError:
                log.warning("store.reject_cache_unreadable")
            else:
                await self._cache_rejects(state)
        try:
            await self._connect()
        except Exception as exc:
            self._degrade(exc)
        await self._replay_pending_into_hot()
        # Mongo and pending updates win. With just a drained SQLite outbox left,
        # the minute in the key alone cannot reconstruct the group's covered steps.
        for group in await self._prune_groups():
            await self.hot.restore_alert(group)

    async def _connect(self) -> None:
        """Index check + warm-up; ``_remote_ready`` only once BOTH succeeded, so a failed or
        timed-out warm-up is retried by the next drain."""
        if self._remote_ready:
            return

        async def connect() -> None:
            await self.remote.init()
            await self._warm(self.clock.now())

        await self.clock.wait_for(connect(), self.init_timeout_s)
        self._remote_ready = True

    async def _warm(self, now: datetime) -> None:
        """Copy the hot window from Mongo into the hot store (hot rows win; no outbox)."""
        cutoff = now - self.hot_window - EVICT_SLACK
        r = self.remote
        for p in await r.all_latest():
            if await self.hot.latest(p.symbol) is None:
                await self.hot.set_latest(p)
        list_states = getattr(r, "all_ingest_states", None)
        if list_states is not None:
            for st in await list_states():
                if st.key == FUTURE_REJECTS_KEY:
                    await self._remember(await self._cache_rejects(st))
                elif await self.hot.get_ingest_state(st.key) is None:
                    await self.hot.set_ingest_state(st)
        else:
            rejects = await r.get_ingest_state(FUTURE_REJECTS_KEY)
            if rejects is not None:
                await self._remember(await self._cache_rejects(rejects))
        d = await r.latest_digest()
        if d is not None and await self.hot.latest_digest() is None:
            await self.hot.add_digest(d)
        alerts = await r.alerts(since=cutoff, limit=WARM_LIMIT)
        for a in alerts:
            await self.hot.restore_alert(a)
            await self._remember(a)
        stories = await r.stories(cutoff, limit=WARM_LIMIT)
        for s in stories:
            if await self.hot.get_story(s.id) is None:
                await self.hot.upsert_story(s)
        await self._retire_old_alert_keys(stories, cutoff)
        tickers = set(self.tickers) | {s.ticker for s in stories}
        tickers |= {t for a in alerts for t in a.tickers}
        for t in sorted(tickers):
            for art in await r.recent_articles(t, cutoff):
                if await self.hot.find_exact(None, art.id, "") is None:
                    await self.hot.upsert_article(art)
            await self.hot.add_ticks(await r.ticks(t, cutoff, now))
        self._warmed = list_states is not None
        log.info("store.warmed", alerts=len(alerts), stories=len(stories), tickers=len(tickers))

    async def _cache_rejects(self, incoming: IngestState) -> IngestState:
        """Each row may have been written without seeing the others. Union sightings before
        replacing the local copy, even for old pending writes replayed after warm-up."""
        current = await self.hot.get_ingest_state(FUTURE_REJECTS_KEY)
        merged: dict[str, datetime] = {}
        for state in (current, incoming):
            if state is not None:
                try:
                    merged = merge_rejects(merged, parse_rejects(state.cursor))
                except ValueError:
                    log.warning("store.reject_cursor_unreadable")
        prune_rejects(merged, self.clock.now())
        latest = incoming
        if (
            current
            and current.last_success
            and (not incoming.last_success or current.last_success > incoming.last_success)
        ):
            latest = current
        row = latest.model_copy(update={"cursor": dump_rejects(merged)})
        await self.hot.set_ingest_state(row)
        return row

    async def _retire_old_alert_keys(self, stories: Sequence[Story], cutoff: datetime) -> None:
        """A story still inside the window can have alerted before it (a story that runs for
        days). Those alert rows are not warmed, so without their dedupe keys a restart would
        let the story alert a second time and only Mongo's unique index, after the push,
        would notice. Rebuild the keys from Mongo, as if the rows had just been evicted."""
        older = getattr(self.remote, "alerts_for_stories", None)
        if older is None or not stories:
            return
        rows = await older([s.id for s in stories], cutoff)
        for a in rows:
            self.hot.retire_alert_key(a.dedupe_key, a.id)
            await self._remember(a)
        if rows:
            log.info("store.alert_keys_rebuilt", keys=len(rows))

    @contextmanager
    def _recovery_write(self) -> Iterator[None]:
        """Neither maintaining nor expiring an offline copy may abort recovery."""
        started = self.clock.mono()
        try:
            yield
        except Exception as exc:
            log.warning("store.recovery_copy_failed", error=type(exc).__name__)
        elapsed = self.clock.mono() - started
        if elapsed >= 1:
            log.warning("store.recovery_copy_slow", seconds=elapsed)

    async def _cached(self, key: str) -> str | None:
        rows = await self.recovery.read_cache("SELECT v FROM kv WHERE k = ?", (key,))
        return str(rows[0][0]) if rows else None

    async def _remember(self, row: Alert | IngestState, *, local: bool = False) -> None:
        """Keep offline recovery copies during replay and drain, never on enqueue."""
        if isinstance(row, IngestState):
            with self._recovery_write():
                await asyncio.to_thread(self.recovery.kv_set, row.key, row.model_dump_json())
            return
        # A deferred alert can be updated on every poll. Its key only
        # needs one copy, even if the observed price keeps changing.
        key = ALERT_KEY_PREFIX + row.dedupe_key
        with self._recovery_write():
            if await self._cached(key) is None:
                await self.recovery.execute(
                    "INSERT OR IGNORE INTO kv (k, v) VALUES (?, ?)",
                    (key, json.dumps([row.id, row.created_at.isoformat()])),
                )
        if row.kind is AlertKind.MARKET_WIDE:
            key = GROUP_PREFIX + row.id
            with self._recovery_write():
                saved = await self._cached(key)
                value = row.model_dump_json()
                if saved is None or (local and saved != value):
                    await asyncio.to_thread(self.recovery.kv_set, key, value)

    async def _forget(self, key: str) -> None:
        with self._recovery_write():
            await self.recovery.execute("DELETE FROM kv WHERE k = ?", (key,))

    async def _prune_groups(self) -> list[Alert]:
        groups: list[Alert] = []
        floor = self.clock.now() - self.hot_window - EVICT_SLACK
        rows = await self.recovery.read_cache(
            "SELECT k, v FROM kv WHERE k LIKE ?", (GROUP_PREFIX + "%",)
        )
        for key, value in rows:
            try:
                group = Alert.model_validate_json(value)
            except ValueError:
                log.warning("store.group_cache_unreadable")
                await self._forget(key)
                continue
            if group.created_at < floor:
                await self._forget(key)
            elif group.kind is AlertKind.MARKET_WIDE:
                groups.append(group)
        return groups

    async def _prune_alert_keys(self, *, load: bool = False) -> None:
        """Prune at startup and on periodic eviction. Only startup needs to load keys."""
        floor = self.clock.now() - ALERT_KEY_KEEP
        rows = await self.recovery.read_cache(
            "SELECT k, v FROM kv WHERE k LIKE ?", (ALERT_KEY_PREFIX + "%",)
        )
        kept = 0
        for k, v in rows:
            try:
                alert_id, created = json.loads(v)
                stale = datetime.fromisoformat(created) < floor
            except (ValueError, TypeError):
                stale = True
            if stale:
                await self._forget(k)
                continue
            if load:
                self.hot.retire_alert_key(str(k)[len(ALERT_KEY_PREFIX) :], str(alert_id))
                kept += 1
        if kept:
            log.info("store.alert_keys_loaded", keys=kept)

    async def _replay_pending_into_hot(self) -> None:
        query = "SELECT id, op, doc FROM outbox ORDER BY id"
        rows = self.localdb.fetch_sync(query)
        rejects = await self.recovery.read_cache(query)
        self._pending_rejects = len(rejects)
        rows.extend(rejects)
        for _, op, doc in rows:
            try:
                copy = await self._apply(self.hot, op, json.loads(doc), hot=True)
                if copy is not None:
                    await self._remember(copy, local=True)
            except Exception as exc:  # the hot copy is best effort; Mongo gets the row anyway
                log.warning("store.hot_replay_failed", op=op, error=type(exc).__name__)
        if rows:
            log.info("store.outbox_pending", rows=len(rows))

    async def close(self) -> None:
        """One last bounded drain, then close Mongo. Pending rows stay in SQLite for the
        next start."""
        if self._closed:
            return
        self._closed = True
        try:
            # Finish the local queue even if Mongo is unavailable during drain.
            if self._reject_writer is not None:
                await asyncio.shield(self._reject_writer)
            await self.drain()
        except Exception as exc:
            log.warning("store.final_drain_failed", error=type(exc).__name__)
        try:
            await self._call(self.remote.close())
        except Exception as exc:
            log.warning("store.close_failed", error=type(exc).__name__)
        await self.hot.close()

    async def ping(self) -> bool:
        """The store always answers (hot window); ``False`` means Mongo is behind."""
        return self.mode is StoreMode.MONGO

    # ================================================================ outbox
    def _enqueue(self, collection: str, op: str, payload: Any) -> None:
        self.localdb.execute_sync(
            INSERT_OUTBOX,
            (collection, op, json.dumps(_enc(payload)), self.clock.now().isoformat()),
        )
        if self._wake is not None:
            self._wake.set()

    async def _apply(
        self, target: Any, op: str, raw: Any, *, hot: bool = False
    ) -> Alert | IngestState | None:
        """Run one outbox row against ``target`` (Mongo, or the hot store on start-up)."""
        data = _dec(raw)
        if op in _MODEL_OPS:
            model = _MODEL_OPS[op][1].model_validate(data)
            if isinstance(model, IngestState) and model.key == FUTURE_REJECTS_KEY:
                # Never send an older partial cursor over the union loaded at startup.
                row = await self._cache_rejects(model)
                if not hot:
                    await target.set_ingest_state(row)
                return row
            if isinstance(model, Alert):
                if op == "update_alert":
                    try:
                        await target.update_alert(model)
                    except KeyError:  # the add row was dead-lettered or predates the window
                        await target.restore_alert(model)
                else:
                    await target.restore_alert(model)
                return model
            await getattr(target, op)(model)
        elif op == "add_ticks":
            await target.add_ticks([PriceTick.model_validate(t) for t in data])
        elif op == "upsert_bars":
            await target.upsert_bars([PriceBar.model_validate(b) for b in data])
        elif op == "compact":
            await target.compact(
                data["kind"],
                data["from_tier"],
                data["to_tier"],
                data["older_than"],
                data["unset_fields"],
                skip_alerted=bool(data.get("skip_alerted", False)),
            )
        elif op == "expire":
            await target.expire(data["now"])
        elif op == "add_retention_run":
            fn = getattr(target, "add_retention_run", None)
            if fn is not None and not hot:
                await fn(data)
        else:
            raise ValueError(f"unknown outbox op {op!r}")
        return None

    def _dead_letter(self, row: tuple[Any, ...], exc: BaseException) -> None:
        row_id, collection, op, doc, created = row
        err = f"{type(exc).__name__}: {str(exc)[:500]}"
        self.localdb.execute_sync(
            "INSERT OR REPLACE INTO outbox_dead (id, collection, op, doc, created, error)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (row_id, collection, op, doc, created, err),
        )
        self.localdb.execute_sync("DELETE FROM outbox WHERE id = ?", (row_id,))
        self.dead += 1
        log.error("store.outbox_dead_letter", op=op, collection=collection, error=err)

    @staticmethod
    async def _finish_write(write: Coroutine[Any, Any, None]) -> None:
        """A worker can commit after cancellation. Finish its bookkeeping before shutdown."""
        pending = asyncio.create_task(write)
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            # A concurrent SQLite error must not replace the caller's cancellation.
            await asyncio.gather(pending, return_exceptions=True)
            raise

    async def drain(self) -> int:
        """Replay pending rows in order until the outbox is empty or Mongo fails. Returns how
        many rows reached Mongo. Never raises: an outage or a systemic refusal (auth, quota,
        several dead rows in a row) pauses with ``mode`` degraded and keeps the rows; only an
        error about one document sends that row to ``outbox_dead``."""
        async with self._drain_lock:
            copies: list[Alert | IngestState] = []
            try:
                return await self._drain(copies)
            finally:
                # Shutdown can cancel a later Mongo request or the copying
                # itself. Finish acknowledged rows before releasing the lock.
                if copies:
                    await self._finish_write(self._save_copies(copies))

    async def _save_copies(self, copies: list[Alert | IngestState]) -> None:
        for row in copies:
            await self._remember(row, local=True)

    async def _drain_rejects(self, copies: list[Alert | IngestState]) -> int:
        """Replay the independent reject queue, including offline batches."""
        if not self._pending_rejects:
            return 0
        async with self._reject_lock:
            rows = await self.recovery.fetch("SELECT id, op, doc FROM outbox ORDER BY id")
        for row_id, op, doc in rows:
            copy = await self._call(self._apply(self.remote, op, json.loads(doc)))
            if copy is not None:
                copies.append(copy)
            await self._finish_write(self._ack_reject(row_id))
        return len(rows)

    async def _ack_reject(self, row_id: int) -> None:
        await self.recovery.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
        self._pending_rejects -= 1
        self.drained += 1

    async def _drain(self, copies: list[Alert | IngestState]) -> int:
        moved = 0
        dead_run = 0
        try:
            try:
                await self._connect()
            except Exception as exc:
                raise _Pause(exc) from exc
            while True:
                rows = self.localdb.fetch_sync(
                    "SELECT id, collection, op, doc, created FROM outbox ORDER BY id LIMIT ?",
                    (self.batch,),
                )
                if not rows:
                    break
                for row in rows:
                    try:
                        copy = await self._call(
                            self._apply(self.remote, row[2], json.loads(row[3]))
                        )
                    except asyncio.CancelledError:
                        # A cancelled primary request must not strand the independent
                        # reject queue. Leave any failed reject in SQLite for retry.
                        with self._recovery_write():
                            await self._drain_rejects(copies)
                        raise
                    except Exception as exc:
                        if is_systemic(exc) or dead_run + 1 >= DEAD_RUN_PAUSE:
                            raise _Pause(exc) from exc
                        self._dead_letter(row, exc)
                        dead_run += 1
                        continue
                    dead_run = 0
                    self.localdb.execute_sync("DELETE FROM outbox WHERE id = ?", (row[0],))
                    if copy is not None:
                        copies.append(copy)
                    moved += 1
                    self.drained += 1
            # A failed reject copy must leave acknowledged alert rows drained.
            try:
                if self._reject_writer is not None:
                    await asyncio.shield(self._reject_writer)
                moved += await self._drain_rejects(copies)
            except Exception as exc:
                raise _Pause(exc) from exc
        except _Pause as pause:
            self._degrade(pause.cause)
            return moved
        if moved or self.mode is StoreMode.MONGO:
            self._recover()
        else:  # nothing was written: only a real answer from Mongo ends an outage
            await self._probe()
        return moved

    async def flush(self) -> bool:
        """Drain now; True only if every queued row (so far) is in Mongo."""
        await self.drain()
        return self.mode is StoreMode.MONGO and self.outbox_depth() == 0

    async def _probe(self) -> None:
        """Idle check so ``/health`` notices an outage even when nothing is queued."""
        try:
            ok = await self._call(self.remote.ping())
        except OUTAGE_ERRORS as exc:
            self._degrade(exc)
            return
        if ok:
            self._recover()
        else:
            self._degrade(ConnectionFailure("ping failed"))

    async def run(self) -> None:
        """The drainer: drain whenever a write arrives (or every ``idle_s``), back off
        1, 2, 4 .. ``backoff_max_s`` s while Mongo is down, trim the hot window when idle."""
        self._wake = asyncio.Event()
        while True:
            self._wake.clear()
            had_rows = self.outbox_depth() > 0
            await self.drain()
            if self.mode is StoreMode.DEGRADED:
                if not had_rows:
                    await self._probe()
                if self.mode is StoreMode.DEGRADED:
                    await self.clock.sleep(self._backoff)
                    self._backoff = min(self._backoff * 2, self.backoff_max_s)
                    continue
            await self._maybe_evict()
            try:
                await self.clock.wait_for(self._wake.wait(), self.idle_s)
            except TimeoutError:
                if self.outbox_depth() == 0:
                    await self._probe()

    async def _maybe_evict(self) -> None:
        now = self.clock.now()
        if self._last_evict is not None and now - self._last_evict < EVICT_EVERY:
            return
        if not self._remote_ready or self.outbox_depth() > 0:
            return  # only rows Mongo already has may leave the hot store
        self._last_evict = now
        removed = self.hot.evict_before(now - self.hot_window - EVICT_SLACK)
        if removed:
            log.info("store.hot_evicted", rows=removed)
        await self._prune_alert_keys()
        await self._prune_groups()

    # ================================================================ read helpers
    def _in_window(self, since: datetime | None) -> bool:
        if since is None:
            return False
        return since >= self.clock.now() - self.hot_window - WINDOW_SLACK

    def _remote_ok(self) -> bool:
        return self.mode is StoreMode.MONGO and self._remote_ready and not self._closed

    async def _remote_read(self, aw: Awaitable[T]) -> T | None:
        """A remote read, or None while degraded / on failure (which degrades)."""
        if not self._remote_ok():
            if hasattr(aw, "close"):
                aw.close()  # never awaited: close the coroutine quietly
            return None
        try:
            return await self._call(aw)
        except OUTAGE_ERRORS as exc:
            self._degrade(exc)
            return None

    @staticmethod
    def _merge[M](remote: Sequence[M] | None, hot: Sequence[M], key: Callable[[M], Any]) -> list[M]:
        out: dict[Any, M] = {}
        for m in remote or ():
            out[key(m)] = m
        for m in hot:
            out[key(m)] = m  # the hot copy is newer
        return list(out.values())

    # ================================================================ prices
    async def add_ticks(self, ticks: Sequence[PriceTick]) -> None:
        if not ticks:
            return
        await self.hot.add_ticks(ticks)
        self._enqueue("price_ticks", "add_ticks", [t.model_dump(mode="python") for t in ticks])

    async def ticks(self, symbol: str, start: datetime, end: datetime) -> list[PriceTick]:
        hot = await self.hot.ticks(symbol, start, end)
        if self._in_window(start):
            return hot
        remote = await self._remote_read(self.remote.ticks(symbol, start, end))
        merged = self._merge(remote, hot, lambda t: (t.ts, t.source))
        return sorted(merged, key=lambda t: (t.ts, t.source))

    async def upsert_bars(self, bars: Sequence[PriceBar]) -> None:
        if not bars:
            return
        await self.hot.upsert_bars(bars)
        self._enqueue("price_bars", "upsert_bars", [b.model_dump(mode="python") for b in bars])

    async def bars(self, symbol: str, res: str, start: datetime, end: datetime) -> list[PriceBar]:
        hot = await self.hot.bars(symbol, res, start, end)
        if self._in_window(start):
            return hot
        remote = await self._remote_read(self.remote.bars(symbol, res, start, end))
        return sorted(self._merge(remote, hot, lambda b: b.bar_id), key=lambda b: b.t)

    async def set_latest(self, p: LatestPrice) -> None:
        await self.hot.set_latest(p)
        self._enqueue("latest_prices", "set_latest", p.model_dump(mode="python"))

    async def latest(self, symbol: str) -> LatestPrice | None:
        got = await self.hot.latest(symbol)
        if got is not None or self._warmed:
            return got  # after warm-up the hot store holds every latest price
        remote = await self._remote_read(self.remote.latest(symbol))
        if remote is not None:
            await self.hot.set_latest(remote)  # cache, not a write
        return remote

    async def all_latest(self) -> list[LatestPrice]:
        return await self.hot.all_latest()

    # ================================================================ news
    async def find_exact(
        self, provider_id: str | None, url_key: str, title_key: str
    ) -> Article | None:
        """Hot window only: the news path must never wait on Mongo, and exact duplicates
        older than the window no longer matter for clustering."""
        return await self.hot.find_exact(provider_id, url_key, title_key)

    async def upsert_article(self, a: Article) -> bool:
        is_new = await self.hot.upsert_article(a)
        self._enqueue("articles", "upsert_article", a.model_dump(mode="python"))
        return is_new

    async def recent_articles(self, ticker: str, since: datetime) -> list[Article]:
        hot = await self.hot.recent_articles(ticker, since)
        if self._in_window(since):
            return hot
        remote = await self._remote_read(self.remote.recent_articles(ticker, since))
        merged = self._merge(remote, hot, lambda a: a.id)
        return sorted(merged, key=lambda a: (a.published_at, a.id))

    async def similar(
        self, ticker: str, vector: Sequence[float], since: datetime, k: int = 10
    ) -> list[tuple[Article, float]]:
        hot = await self.hot.similar(ticker, vector, since, k)
        if self._in_window(since):
            return hot
        remote = await self._remote_read(self.remote.similar(ticker, vector, since, k))
        merged = self._merge(remote, hot, lambda pair: pair[0].id)
        merged.sort(key=lambda pair: (-pair[1], pair[0].id))
        return merged[: max(k, 0)]

    async def upsert_story(self, s: Story) -> None:
        await self.hot.upsert_story(s)
        self._enqueue("stories", "upsert_story", s.model_dump(mode="python"))

    async def get_story(self, story_id: str) -> Story | None:
        got = await self.hot.get_story(story_id)
        if got is not None:
            return got
        return await self._remote_read(self.remote.get_story(story_id))

    async def active_stories(self, ticker: str, since: datetime) -> list[Story]:
        hot = await self.hot.active_stories(ticker, since)
        if self._in_window(since):
            return hot
        remote = await self._remote_read(self.remote.active_stories(ticker, since))
        merged = self._merge(remote, hot, lambda s: s.id)
        return sorted(merged, key=lambda s: (s.last_seen, s.id))

    async def stories(
        self, since: datetime, ticker: str | None = None, limit: int = 100
    ) -> list[Story]:
        hot = await self.hot.stories(since, ticker, limit)
        if self._in_window(since):
            return hot
        remote = await self._remote_read(self.remote.stories(since, ticker, limit))
        merged = self._merge(remote, hot, lambda s: s.id)
        merged.sort(key=lambda s: (s.last_seen, s.id), reverse=True)
        return merged[: max(limit, 0)]

    # ================================================================ alerts and digests
    def _queue_alert(self, op: str, a: Alert) -> None:
        # The outbox already contains the complete row, including its key.
        self._enqueue("alerts", op, a.model_dump(mode="python"))

    async def add_alert(self, a: Alert) -> bool:
        """Dedupe on the hot store, so it never waits on Mongo [O-25]; Mongo's unique index
        backs it up when the row drains."""
        return await self.hot.add_alert(a, persist=lambda row: self._queue_alert("add_alert", row))

    async def restore_alert(self, a: Alert) -> bool:
        """A row that exists already but the hot store lost (start-up rehydration from the
        event log or a snapshot). Queued for Mongo too, whose unique index keeps its copy."""
        return await self.hot.restore_alert(
            a, persist=lambda row: self._queue_alert("add_alert", row)
        )

    async def update_alert(self, a: Alert) -> None:
        """Merge delivered marks (O-67) in hot state, then queue the resulting row."""

        def persist(row: Alert) -> None:
            self._queue_alert("update_alert", row)

        try:
            await self.hot.update_alert(a, persist=persist)
        except KeyError:
            # older than the hot window (e.g. a digest after days away): fetch Mongo's copy
            day = await self._remote_read(self.remote.alerts_on(a.session_day))
            known = next((x for x in day or () if x.id == a.id), None)
            if known is None and day is not None:
                raise  # Mongo answered and does not know it either
            if known is not None:
                await self.hot.restore_alert(known)
                await self.hot.update_alert(a, persist=persist)
            elif not await self.hot.restore_alert(a, persist=persist):
                raise AlertKeyConflict(
                    f"dedupe key {a.dedupe_key!r} belongs to another alert"
                ) from None

    async def alerts(
        self,
        since: datetime | None = None,
        symbol: str | None = None,
        after_seq: int | None = None,
        limit: int = 100,
        tiers: Collection[Tier] | None = None,
    ) -> list[Alert]:
        hot = await self.hot.alerts(since, symbol, after_seq, limit, tiers)
        if self._in_window(since):
            return hot
        remote = await self._remote_read(self.remote.alerts(since, symbol, after_seq, limit, tiers))
        merged = self._merge(remote, hot, lambda a: a.id)
        merged.sort(key=_alert_order)
        return merged[: max(limit, 0)]

    async def alerts_on(self, session_day: date) -> list[Alert]:
        hot = await self.hot.alerts_on(session_day)
        start = self.clock.now() - self.hot_window
        if session_day >= start.date():
            return hot
        remote = await self._remote_read(self.remote.alerts_on(session_day))
        return sorted(self._merge(remote, hot, lambda a: a.id), key=_alert_order)

    async def add_digest(self, d: Digest) -> None:
        await self.hot.add_digest(d)
        self._enqueue("digests", "add_digest", d.model_dump(mode="python"))

    async def latest_digest(self) -> Digest | None:
        got = await self.hot.latest_digest()
        if got is not None:
            return got
        return await self._remote_read(self.remote.latest_digest())

    # ================================================================ ingest state
    async def get_ingest_state(self, key: str) -> IngestState | None:
        got = await self.hot.get_ingest_state(key)
        if got is not None or self._warmed:
            return got  # after warm-up the hot store holds every watermark
        remote = await self._remote_read(self.remote.get_ingest_state(key))
        if remote is not None:
            await self.hot.set_ingest_state(remote)  # cache, not a write
        return remote

    def queue_rejects(self, state: IngestState) -> None:
        """The poller's cursor includes all earlier sightings. Bound the backlog
        to the latest snapshot while a slow write is running."""
        self._next_rejects = state
        if self._reject_writer is None or self._reject_writer.done():
            self._reject_writer = asyncio.create_task(self._write_rejects())

    async def _write_rejects(self) -> None:
        while self._next_rejects is not None:
            state = self._next_rejects
            # The poller keeps the cursor in memory and retries on its next poll.
            with self._recovery_write():
                await self.set_ingest_state(state)
            if self._next_rejects is state:
                self._next_rejects = None

    async def _enqueue_reject(self, s: IngestState) -> None:
        payload = json.dumps(_enc(s.model_dump(mode="python")))
        async with self._reject_lock:
            await self.recovery.execute(
                INSERT_OUTBOX,
                ("ingest_state", "set_ingest_state", payload, self.clock.now().isoformat()),
            )
            self._pending_rejects += 1
        if self._wake is not None:
            self._wake.set()
        await self._cache_rejects(s)

    async def set_ingest_state(self, s: IngestState) -> None:
        if s.key == FUTURE_REJECTS_KEY:
            # Merge after the asynchronous write in case Mongo recovered meanwhile.
            await self._finish_write(self._enqueue_reject(s))
            return
        await self.hot.set_ingest_state(s)
        self._enqueue("ingest_state", "set_ingest_state", s.model_dump(mode="python"))

    # ================================================================ retention
    async def compact(
        self,
        kind: str,
        from_tier: int,
        to_tier: int,
        older_than: datetime,
        unset_fields: Sequence[str],
        *,
        skip_alerted: bool = False,
    ) -> int:
        """Compacts the hot rows now (the count returned) and queues the same step for
        Mongo, where it runs as one ``update_many`` when the row drains."""
        n = await self.hot.compact(
            kind, from_tier, to_tier, older_than, unset_fields, skip_alerted=skip_alerted
        )
        self._enqueue(
            kind,
            "compact",
            {
                "kind": kind,
                "from_tier": from_tier,
                "to_tier": to_tier,
                "older_than": older_than,
                "unset_fields": list(unset_fields),
                "skip_alerted": skip_alerted,
            },
        )
        return n

    async def expire(self, now: datetime) -> int:
        n = await self.hot.expire(now)
        self._enqueue("ttl", "expire", {"now": now})
        return n

    async def add_retention_run(self, run: Mapping[str, Any]) -> None:
        self._enqueue("retention_runs", "add_retention_run", dict(run))
