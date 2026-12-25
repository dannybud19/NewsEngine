"""Engine: the one place that wires every component (ARCH 3, 16) [O-07, O-09, O-38, O-41,
O-43, D-02, D-04, D-10].

One process, one asyncio loop. ``Engine.build`` creates the components; ``start`` restores the
last-known state and launches the supervised children:

| child       | what it does                                                             |
|-------------|--------------------------------------------------------------------------|
| heartbeat   | wake detection every 5 s (``engine.wake``)                               |
| prices      | price polls on the session cadence; offline -> waits on the network gate |
| news        | primaries + media fan-in, clustering, story evaluation                  |
| enrichment  | on-demand outlet lookups (Google News), never blocking a decision       |
| summaries   | re-summarise unsummarised alerts once the summariser is back            |
| digest      | work-start digest (also checked before every price evaluation)          |
| snapshot    | ``state/last_known.json`` every 30 s and on stop                        |
| retention   | rollups, tier compaction, TTL; at start and every 15 min (P9b)          |
| outbox      | drains the SQLite outbox to Mongo (only with ``DurableStore``, P9b)     |
| sweeper     | closes stories past their window                                        |
| catch-up    | wake and restart: network wait, backfill, digest                        |

Start-up order (ARCH 3.2): load the snapshot (the API can serve at once), re-add alerts the
durable event log knows but the store lost, seed reference closes, reload open stories,
rebuild gate state from today's stored alerts [O-38], then poll. A restart and a wake share
the catch-up path: backfill ``[watermark, now]`` with ``is_backfill`` (digest only, never a
live push), then the digest, then live polling judges the current state once; a move still
ongoing at wake pushes only if it was not alerted before (dedupe keys and rebuilt gates stop
re-fires) [O-09, O-41].

Every price poll and every story update runs the same path: ``evaluate(ticker)`` ->
``Decider`` -> ``AlertGates.submit`` (store dedupe backstop) -> composer -> bus. Ingestion,
backfill and evaluation hold one lock, so a backfill never interleaves with a live poll.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections import deque
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast

import httpx

from newsengine import __version__
from newsengine.alerts.composer import AlertComposer, PriceStateLike, name_cause
from newsengine.alerts.presentation import original_alert, present_event
from newsengine.bus.bus import EventBus
from newsengine.bus.log import EventLog, MemoryEventLog, SqliteEventLog
from newsengine.clock import Clock
from newsengine.cluster.clusterer import Clusterer
from newsengine.cluster.embedder import Embedder, make_embedder
from newsengine.config import Settings
from newsengine.digest.builder import DigestBuilder
from newsengine.engine.backfill import Backfiller, BackfillOffline, BackfillReport
from newsengine.engine.factory import (
    PROVIDER_HOSTS,
    LimitedEnricher,
    ProviderSet,
    build_chains,
    build_providers,
    make_quotas,
)
from newsengine.engine.retention import TIER_AGES, RetentionJob
from newsengine.engine.storage import build_store
from newsengine.engine.supervisor import Supervisor
from newsengine.engine.wake import Heartbeat, WakeEvent
from newsengine.localdb import LocalDB
from newsengine.logging import get_logger
from newsengine.market.calendar import MarketCalendar, StaticCalendar
from newsengine.market.quiet import QuietHours
from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    BarRes,
    BreakerState,
    Cause,
    Digest,
    DigestReason,
    Freshness,
    IngestState,
    LatestPrice,
    ReasonStatus,
    Session,
    Story,
    StoryStatus,
    Tier,
)
from newsengine.news.poller import GAP_KEY, NewsPoller
from newsengine.news.relevance import RelevanceGate
from newsengine.prices.book import PriceBook, PriceState
from newsengine.prices.poller import PricePoller
from newsengine.prices.service import PriceService
from newsengine.recording.replay import ReplayTransport
from newsengine.reliability.netgate import NetworkGate
from newsengine.scheduling import Cadence
from newsengine.scoring.candidates import AlertCandidate
from newsengine.scoring.cause import NAMED_TYPES, grade
from newsengine.scoring.decide import Decider
from newsengine.scoring.enrich import EnrichmentTrigger
from newsengine.scoring.gates import CAUSE_WINDOW, UNRECONCILED_ARM_BASE, AlertGates, GateResult
from newsengine.scoring.score import judge, move_since_news
from newsengine.scoring.split_guard import SplitGuard
from newsengine.store.base import Store
from newsengine.store.durable import DurableStore
from newsengine.store.ingest import FUTURE_REJECTS_KEY
from newsengine.store.local import LocalStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.snapshot import SNAPSHOT_FILE, Snapshot
from newsengine.summarise.base import Summariser
from newsengine.summarise.second_opinion import Ask, SecondOpinion
from newsengine.summarise.service import SummaryService, build_summary_service
from newsengine.wording import (
    CLOSE_NOT_CONFIRMED,
    NO_LIVE_PRICE,
    NO_PRICE_YET,
    STEP_HELD,
    confirmed_text,
    on_hold_text,
)

log = get_logger(__name__)

INITIAL_MOVES_KEY = "engine:initial_moves"  # SQLite kv: holds awaiting Mongo history
# SQLite kv: set once this file has seen Mongo history, so it knows every alert since.
HISTORY_KNOWN_KEY = "engine:history_known"
RESETS_KEY = "engine:resets"
PRICE_WATERMARK_KEY = "price:poll"
NAP_CHUNK_S = 5.0  # O-30: sleeps never longer than 5 s
NEWS_MAX_NAP = timedelta(seconds=60)
MIN_NAP = timedelta(seconds=1)  # a loop always sleeps a little, so it can never spin
OUTAGE_BACKFILL_S = 300.0  # an outage longer than this is backfilled on reconnect
CATCHUP_MAX_BACKOFF_S = 300.0
# live polling waits for a failing catch-up at most this long (or this many failures),
# then resumes and the gap is retried in the background [D-02, O-07]
CATCHUP_BLOCK_S = 120.0
CATCHUP_BLOCK_FAILURES = 3
# With the market closed prices are read once after a start or a sleep this long, and then
# again only while a price or a confirmed close is missing.
CLOSED_READ_GAP_S = 3600.0
CLOSED_READ_RETRY = timedelta(minutes=5)
SWEEP_EVERY = timedelta(minutes=10)
SUMMARY_SWEEP_EVERY = timedelta(seconds=60)
SUMMARY_SWEEP_LOOKBACK = timedelta(hours=2)
DIGEST_CHECK_EVERY = timedelta(seconds=30)
SEED_CLOSE_LOOKBACK = timedelta(days=10)
STORY_ARTICLE_LOOKBACK = timedelta(hours=72)
REHYDRATE_EVENTS = 10_000
ALERT_EVENT_TYPES = ("alert", "alert_deferred", "alert_updated")
PUBLISHED_TIERS = (Tier.INTERRUPT, Tier.DIGEST_PRIORITY)

Divert = Callable[[AlertCandidate], bool]


@dataclass(frozen=True)
class CatchUp:
    """A pending wake or restart catch-up (ARCH 3.2 steps 3 to 7)."""

    reason: DigestReason
    requested_at: datetime
    gap_s: float = 0.0


def _fingerprint(a: Alert) -> tuple[Any, ...]:
    """The fields whose change is worth an ``alert_updated`` event. A drifting move alone is
    not (story candidates come back as an update on every poll, P6b note)."""
    return (
        a.tier,
        a.story_id,
        tuple(a.members),
        a.ladder_level,
        a.reason,
        a.reason_status,
        a.corroboration,
        a.cause,
    )


class Engine:
    def __init__(
        self,
        *,
        settings: Settings,
        clock: Clock,
        store: Store,
        calendar: MarketCalendar,
        localdb: LocalDB,
        event_log: EventLog,
        providers: ProviderSet,
        summary_service: SummaryService,
        embedder: Embedder,
        snapshot: Snapshot | None,
        second_opinion: SecondOpinion | None = None,
        prune_recordings: bool = False,
        heartbeat_tick: float = 5.0,
        heartbeat_gap: float = 30.0,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.store = store
        self.calendar = calendar
        self.localdb = localdb
        self.event_log = event_log
        self.providers = providers
        self.snapshot = snapshot
        self.prune_recordings = prune_recordings
        self.symbols = list(settings.symbols)
        self.quiet = QuietHours(settings.quiet_hours)
        self.bus = EventBus(event_log, clock)
        self._bg: set[asyncio.Future[Any]] = set()
        if isinstance(store, DurableStore):
            # mongo -> mongo_degraded -> mongo flips become bus status events [O-25]
            store.on_status = self._on_store_status
        self.retention = RetentionJob(store, clock, calendar, self.symbols)

        # ---- network gate and chains [O-43, O-54]
        probe = self._probe if providers.price else None
        self.netgate = NetworkGate(
            clock,
            bus_cb=self._on_netgate,
            probe=probe,
            probe_interval_s=settings.network.offline_probe_interval_s,
            hosts=PROVIDER_HOSTS,
        )
        names = [p.name for p in providers.price] + [p.name for p in providers.media]
        self.quotas = make_quotas(settings, localdb, clock, names)
        self.price_chain, self.news_chain = build_chains(
            providers, settings, clock, self.netgate, self.quotas
        )

        # ---- prices
        self.book = PriceBook(calendar, settings, clock=clock)
        pcfg = settings.providers.price
        self.price_service = PriceService(
            self.price_chain,
            clock,
            self.book,
            cross_check_every=pcfg.cross_check_every,
            frozen_polls=pcfg.frozen_polls,
            on_event=self._on_price_event,
        )
        self.price_poller = PricePoller(
            self.price_service,
            store,
            calendar,
            Cadence.price(float(pcfg.regular_interval_s), float(pcfg.extended_interval_s)),
            tickers=self.symbols,
            rng=random.Random(settings.app.seed),
        )

        # ---- news
        self.relevance = RelevanceGate(
            settings.tickers,
            relevance_min=settings.scoring.relevance_min,
            roundup_min_tickers=settings.scoring.roundup_min_tickers,
        )
        self.news_poller = NewsPoller(
            providers.primaries,
            self.news_chain,
            store,
            self.relevance,
            clock,
            fan_in=settings.providers.news.fan_in,
            limiters={
                p.name: providers.limiters[p.name]
                for p in providers.primaries
                # EDGAR acquires its limiter per HTTP request inside the adapter [O-60(b)]
                if p.name in providers.limiters and p.name != "edgar"
            },
            seed=settings.app.seed,
        )
        aliases = {t.symbol: [t.company, *t.aliases] for t in settings.tickers}
        self.clusterer = Clusterer(
            store,
            embedder,
            settings.clustering,
            clock,
            aliases=aliases,
            executives={t.symbol: t.executives for t in settings.tickers},
            refine=second_opinion.refine if second_opinion is not None else None,
        )
        self.second_opinion = second_opinion
        if second_opinion is not None:
            second_opinion.on_answer = lambda story_id, ticker: self._spawn(
                self._on_second_opinion(story_id, ticker)
            )

        # ---- decisions [O-38, O-40, O-41]
        split = SplitGuard(settings)
        self.decider = Decider(settings, calendar, split_guard=split)
        self._states: dict[str, PriceState] = {}
        self.gates = AlertGates(
            settings, self.quiet, calendar, clock, peers=self._peer_states, split_guard=split
        )
        self.summary_service = summary_service
        companies = {t.symbol: t.company for t in settings.tickers}
        # store=None: the engine writes alerts itself, so a late patch never overwrites the
        # gates' row with the composer's copy
        self.composer = AlertComposer(
            summary_service,
            _ComposerBook(self),
            None,
            clock,
            companies=companies,
            max_articles=settings.summariser.max_articles,
        )
        self.digest_builder = DigestBuilder(
            store,
            self.quiet,
            settings,
            gates=self.gates,
            article_for_url=self.clusterer.article_for_url,
        )
        self.enrichment: EnrichmentTrigger | None = None
        if providers.enricher is not None:
            enricher = LimitedEnricher(
                providers.enricher,
                providers.limiters.get(providers.enricher.name),
                self.netgate,
            )
            self.enrichment = EnrichmentTrigger(
                enricher, 64, clock, cfg=settings, on_result=self._on_enriched
            )

        # ---- runtime
        self.supervisor = Supervisor(clock)
        self.heartbeat = Heartbeat(
            clock, self.bus, tick=heartbeat_tick, gap=heartbeat_gap, on_wake=self._on_wake
        )
        self.backfiller = Backfiller(
            self,
            {"price": self.price_chain, "news": self.news_chain},
            store,
            calendar,
        )
        self._lock = asyncio.Lock()
        self._catchup: CatchUp | None = None
        self._catchup_event = asyncio.Event()
        self._catchup_retry_at: datetime | None = None
        self._catchup_failures = 0
        self._catchup_first_try: datetime | None = None
        # set once live polling stopped waiting: the frozen gap is retried in the background
        self._catchup_gap: tuple[datetime, datetime] | None = None
        self._fingerprints: dict[str, tuple[Any, ...]] = {}
        self._individual_pushes: deque[Alert] = deque(maxlen=REHYDRATE_EVENTS)
        self._recovered_group_times: dict[str, datetime] = {}
        self._fsp_at: dict[str, datetime] = {}  # story id -> first_seen its price belongs to
        self._stale: dict[str, bool] = {}
        # Tickers whose first live quote is still to be judged: no source knew their
        # history when the engine started [O-41, O-77]. The holds are in the gates.
        self._pending: set[str] = set()
        self._history_day: date | None = None
        self._snapshot_history: dict[str, Any] | None = None
        self._unreconciled: set[str] = set()  # tickers started without stored history
        self._refloor: set[str] = set()  # unknown as of this start: arms raised before are void
        self._quoted: set[str] = set()  # tickers with a live quote since this start
        self._startup_deadline: datetime | None = None
        self._summary_tried: dict[str, datetime] = {}  # alert id -> last sweeper attempt
        self.started_at: datetime | None = None
        self.last_price_poll: datetime | None = None
        self._closed_read = True  # read the prices once even if the market is closed
        self._closed_read_at: datetime | None = None  # not before this
        self.last_digest_at: datetime | None = None
        self.last_backfill: BackfillReport | None = None
        self.running = False
        self.backfill_min_gap = timedelta(seconds=3 * float(pcfg.regular_interval_s))

    # ================================================================ build
    @classmethod
    def build(
        cls,
        settings: Settings,
        clock: Clock,
        store: Store | None = None,
        *,
        providers: ProviderSet | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        summariser: Summariser | None = None,
        embedder: Embedder | None = None,
        event_log: EventLog | None = None,
        calendar: MarketCalendar | None = None,
        localdb: LocalDB | None = None,
        state_dir: str | Path | None = None,
        record: bool | None = None,
        heartbeat_tick: float = 5.0,
        second_opinion_client: object | None = None,
    ) -> Engine:
        """Wire the engine. ``state_dir`` enables the snapshot and the durable SQLite event
        log (serve mode); without it everything stays in memory (tests, replay).
        ``providers`` overrides the adapters; else they are built from settings with
        ``transport`` (respx, ``ReplayTransport`` or a fake market) in place of the network.
        ``store=None`` picks the store from settings: Mongo behind the SQLite outbox when
        ``MONGODB_URI`` is set, else in-memory (``engine.storage``, P9b)."""
        cal = calendar or StaticCalendar(
            pre=settings.market.pre,
            post_end=settings.market.post_end,
            early_close_post_end=settings.market.early_close_post_end,
        )
        state = Path(state_dir) if state_dir is not None else None
        db = localdb or LocalDB(state / "local.sqlite3" if state is not None else ":memory:")
        log_ = event_log or (SqliteEventLog(db) if state is not None else MemoryEventLog())
        store = store if store is not None else build_store(settings, clock, db)
        record = settings.app.record if record is None else record
        provs = providers or build_providers(
            settings, clock, cal, transport=transport, record=record
        )
        service = build_summary_service(settings, clock, db, summariser=summariser, record=record)
        return cls(
            settings=settings,
            clock=clock,
            store=store,
            calendar=cal,
            localdb=db,
            event_log=log_,
            providers=provs,
            summary_service=service,
            second_opinion=SecondOpinion(settings, clock, db, client=second_opinion_client)
            if settings.second_opinion.enabled
            else None,
            embedder=embedder or make_embedder(settings.clustering),
            # Serve mode owns prior recordings even when recording is now off.
            # Demo and replay must never prune the live directory.
            prune_recordings=not isinstance(transport, ReplayTransport)
            and (record or state is not None),
            snapshot=Snapshot(state / SNAPSHOT_FILE, clock) if state is not None else None,
            heartbeat_tick=heartbeat_tick,
        )

    # ================================================================ small helpers
    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # called outside the loop (sync code): nothing to run it on
            coro.close()
            return
        task = asyncio.ensure_future(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def _on_netgate(self, kind: str, payload: dict[str, Any]) -> None:
        self._spawn(self.bus.publish("status", {"kind": kind, **payload}))
        if kind == "online" and float(payload.get("down_s") or 0.0) > OUTAGE_BACKFILL_S:
            # a long Wi-Fi outage is a gap like a sleep: backfill it before polling on
            self._request_catch_up(
                CatchUp(DigestReason.RECONNECT, self.clock.now(), float(payload["down_s"]))
            )

    def _on_store_status(self, kind: str, payload: dict[str, Any]) -> None:
        self._spawn(self.bus.publish("status", {"kind": kind, **payload}))

    def _on_price_event(self, kind: str, payload: dict[str, Any]) -> None:
        if kind in ("price_provider_changed", "price_disagreement", "prev_close_mismatch"):
            self._spawn(self.bus.publish("status", {"kind": kind, **payload}))

    async def _probe(self) -> object:
        """One cheap call to the first price provider, outside the chain, so a probe never
        touches breakers or quotas [O-43]."""
        return await self.providers.price[0].get_quotes(self.symbols[:1])

    def _peer_states(self) -> dict[str, PriceState]:
        return dict(self._states)

    def ticker_config(self, symbol: str) -> Any:
        return self.settings.ticker(symbol)

    # ================================================================ lifecycle
    async def start(self, *, run_children: bool = True) -> None:
        """Serve local state first. Reconcile gates before any polling [D-02, O-38]."""
        self.started_at = self.clock.now()
        if self.clusterer.embedder.name == "hashing":
            log.warning(
                "engine.semantic_clustering_disabled",
                embedder="hashing",
                action="For MiniLM install the ml extra or build Docker with --build-arg ML=1",
            )
        data = self.snapshot.load() if self.snapshot is not None else None
        if data is not None:
            self._restore(data)
        if isinstance(self.store, DurableStore) and run_children:
            await self.store.init_local()
        else:
            await self.store.init()
        self.news_poller.start_reject_load()
        if data is not None:
            await self._restore_rejects(data)
            await self._restore_prices(data)
        await self._rehydrate_alerts(self.read_store)

        if run_children:
            self.supervisor.add("heartbeat", self.heartbeat.run)
        if isinstance(self.store, DurableStore) and run_children:
            # One budget for the whole startup, however often the drainer restarts [D-02].
            self._startup_deadline = self.started_at + timedelta(seconds=self.store.init_timeout_s)
            self.supervisor.add("outbox", lambda: self._run_outbox(data))
        else:
            await self._resume(data)
            if run_children:
                self._add_children()
        if run_children:
            await self.supervisor.start()

    async def _run_outbox(self, data: dict[str, Any] | None) -> None:
        """The drainer owns Mongo startup. A drainer restart skips reconciliation."""
        assert isinstance(self.store, DurableStore)
        if not self.running:
            deadline = self._startup_deadline or self.clock.now()
            await self.store.wait_until_warm(deadline)
            mongo = await self.store.ping()
            if not mongo:
                self.store.on_warm = self._reconcile_after_outage
            await self._resume(data, deadline=deadline, mongo=mongo)
            self._add_children()
        await self.store.run()

    async def _merge_history(self, store: Store, *, mongo: bool) -> None:
        """The one place where what was delivered and what is held is put together, at
        every start and at every recovery [O-41, O-51, O-77].

        Sources: the snapshot, the event log and the SQLite alert cache (all three are in
        ``store`` by now), Mongo once it has been read (``mongo``), the hold and reset
        records in SQLite and in the snapshot, and what this run already holds.

        - Delivered steps are the union: the gates are rebuilt from every alert in
          ``store``, and their arm counters only go up.
        - A hold is the highest level any source has. Joining never lowers or drops one.
        - History is known when one source vouches for it: Mongo, or a SQLite file that
          has seen Mongo history or carries today's record. Only when none does is every
          ticker unknown: its first live quote is judged and a move standing on it is
          held [O-77]. A missing snapshot alone changes nothing.
        - Nothing is cleared here except through ``AlertGates.settle_history``: the saved
          resets, by the normal reset rule, and a hold whose own alert turned up."""
        day = self.calendar.session_day(self.clock.now())
        if self._history_day != day:
            self._pending.clear()
            self._unreconciled.clear()
            self._history_day = day
        saved = self.localdb.kv_get(INITIAL_MOVES_KEY)
        local = self._read_history(saved, day)
        resets = self._read_history(self.localdb.kv_get(RESETS_KEY), day)
        snap = self._read_history(self._snapshot_history, day)
        self._pending |= set(local.get("pending", ())) & set(self.symbols)
        if mongo:
            # Mongo has answered: history is known for every ticker, so a first quote
            # still to come is an ordinary quote. Holds already made stay [O-77].
            self._pending.clear()
            self._unreconciled.clear()
            self._mark_history_known()
        elif self.localdb.kv_get(HISTORY_KNOWN_KEY) == "1" or saved:
            self._unreconciled |= set(local.get("unreconciled", ())) & set(self.symbols)
            # "Live" is one rule: a step is crossed live only between two quotes of this
            # run. A ticker whose history is still unknown has its first quote of every
            # run judged, whatever an earlier run held or recorded: what moved while the
            # engine was stopped was not seen, so it is held, not alerted [O-77]. A reset
            # this file saw makes the ticker's history known from there on: every alert
            # since is in this file, so it is not judged again.
            reset_seen = {sym for sym, _ in _resets_of(resets)}
            self._pending |= self._unreconciled - self._quoted - reset_seen
        else:
            # Nothing can say what was sent: every ticker starts over and is judged on
            # its first live quote. Arms raised by an earlier start are void.
            self._pending = set(self.symbols)
            self._unreconciled = set(self.symbols)
            self._refloor = set(self.symbols)
        self.gates.merge_history(
            day,
            holds=[*_holds_of(local), *_holds_of(snap)],
            resets=[*_resets_of(resets), *_resets_of(snap)],
        )
        self.gates.drop_unused_floors(keep=self._unreconciled)
        await self._reconcile(store)
        self._floor_unknown_arms()
        if not self._unreconciled and self.gates.settle_history():
            await self.store.set_ingest_state(self.gates.arm_record(self.clock.now()))
        self._save_history()
        held = self._held_moves()
        if held:
            log.warning("engine.initial_moves_still_held", held=held, until="a live reset")

    def _read_history(self, raw: Any, day: date) -> dict[str, Any]:
        """A saved hold or reset record, if it is readable and of today."""
        try:
            saved = json.loads(raw) if isinstance(raw, str) and raw else raw
            if isinstance(saved, dict) and saved.get("day") == day.isoformat():
                return saved
        except ValueError:
            log.warning("engine.initial_moves_unreadable")
        return {}

    def _mark_history_known(self) -> None:
        if self.localdb.kv_get(HISTORY_KNOWN_KEY) != "1":
            self.localdb.kv_set(HISTORY_KNOWN_KEY, "1")

    def _history_record(self) -> dict[str, Any] | None:
        holds = self.gates.standing
        if self._history_day is None or not (self._unreconciled or self._pending or holds):
            return None
        return {
            "day": self._history_day.isoformat(),
            "pending": sorted(self._pending),
            "unreconciled": sorted(self._unreconciled),
            "holds": {
                sym: {d: [level, since.isoformat()] for d, (level, since) in dirs.items()}
                for sym, dirs in holds.items()
            },
        }

    def _resets_record(self) -> dict[str, Any] | None:
        if self._history_day is None or not self.gates.resets:
            return None
        return {
            "day": self._history_day.isoformat(),
            "resets": {sym: at.isoformat() for sym, at in self.gates.resets.items()},
        }

    def _save_history(self) -> None:
        """Write holds and resets through to SQLite at once: a crash must not forget them."""
        for key, record in (
            (INITIAL_MOVES_KEY, self._history_record()),
            (RESETS_KEY, self._resets_record()),
        ):
            value = json.dumps(record) if record else ""
            if (self.localdb.kv_get(key) or "") != value:
                self.localdb.kv_set(key, value)

    def _held_moves(self) -> dict[str, Any]:
        """Held price-only steps as the signed ladder level, for /health and the log."""
        out: dict[str, Any] = {}
        for sym, dirs in self.gates.standing.items():
            signed = [lvl if d == "up" else -lvl for d, (lvl, _) in sorted(dirs.items())[::-1]]
            out[sym] = signed[0] if len(signed) == 1 else signed
        return out

    def _price_alerts(self, now: datetime) -> dict[str, Any]:
        """For /health: which stocks cannot make a price alert now, and why. The rules live in
        the Decider and the gates; without this a hold looks like a quiet day."""
        why: dict[str, str] = {}
        news_waits = False
        for sym in self.symbols:
            st = self.book.state(sym, now)
            news_waits |= st.price is None
            if st.price is None:
                why[sym] = NO_PRICE_YET
            elif st.ref_price is None or st.ref_provisional:
                why[sym] = CLOSE_NOT_CONFIRMED
            elif st.freshness is Freshness.DEAD:
                why[sym] = NO_LIVE_PRICE
            elif self.gates.standing.get(sym):
                why[sym] = STEP_HELD
        text = on_hold_text(list(why.values()), news_waits=news_waits)
        return {"on_hold": bool(why), "why": text, "tickers": why}

    def _floor_unknown_arms(self) -> None:
        """Alerts made before Mongo history is read must not reuse a stored alert's key.

        The stored arm counter is unknown, so these tickers start on an arm that no
        earlier run of this session day can have reached [O-51]. An alert made on that
        arm carries it, so the local alert cache restores it after a restart or crash."""
        now = self.clock.now()
        if not self._unreconciled or self._history_day is None:
            return
        midnight = datetime.combine(self._history_day, time.min, tzinfo=UTC)
        floor = UNRECONCILED_ARM_BASE + max(0, int((now - midnight).total_seconds()))
        for sym in self._unreconciled:
            self.gates.raise_arm(sym, floor, now, renew=sym in self._refloor)
        self._refloor.clear()

    @property
    def read_store(self) -> Store:
        """Keep API reads local through close seeding and gate rebuild [D-02]."""
        if isinstance(self.store, DurableStore) and not self.running:
            return self.store.hot
        return self.store

    async def _resume(
        self,
        data: dict[str, Any] | None,
        *,
        deadline: datetime | None = None,
        mongo: bool = True,
    ) -> None:
        now = self.clock.now()
        if data is not None:
            await self._restore_ingest(data)
        if deadline is None:
            await self._seed_closes(now)
        elif deadline > now:
            # Seeding is optional: any Mongo failure here starts from local closes [D-02].
            try:
                await self.clock.wait_for(self._seed_closes(now), (deadline - now).total_seconds())
            except TimeoutError:
                log.warning("engine.close_seed_timeout")
            except Exception as exc:
                log.warning("engine.close_seed_failed", error=type(exc).__name__)
        if isinstance(self.store, DurableStore):
            await self._merge_history(self.read_store, mongo=mongo)
        else:
            await self._reconcile(self.read_store)
        self._request_catch_up(CatchUp(DigestReason.RESTART, self.clock.now()))
        self.running = True
        log.info("engine.started", tickers=self.symbols, snapshot=data is not None)

    async def _reconcile_after_outage(self) -> None:
        """Join remote and local history between polls, before the first drain."""
        assert isinstance(self.store, DurableStore)
        async with self._lock:
            await self._merge_history(self.store.hot, mongo=True)
            if self._catchup is None:
                await self.digest_if_due(self.clock.now(), restarted=True)
            self.store.on_warm = None

    async def _reconcile(self, store: Store) -> None:
        now = self.clock.now()
        for price in await store.all_latest():
            self.book.restore_latest(price, now)
        st = await store.get_ingest_state(PRICE_WATERMARK_KEY)
        if (
            st is not None
            and st.watermark is not None
            and (self.last_price_poll is None or self.last_price_poll < st.watermark)
        ):
            self.last_price_poll = st.watermark
        await self.clusterer.load_active(now, source=store)
        await self.gates.rebuild(store, now)
        for a in list(self.gates.alerts.values()) + list(self.gates.story_alerts.values()):
            self._fingerprints[a.id] = _fingerprint(a)
        latest = await store.latest_digest()
        if latest is not None and (
            self.last_digest_at is None or latest.created_at > self.last_digest_at
        ):
            self.last_digest_at = latest.created_at
        if self.last_digest_at is None:
            self.last_digest_at = now

    def _add_children(self) -> None:
        sup = self.supervisor
        sup.add("prices", self._price_loop)
        sup.add("news", self._news_loop)
        if self.enrichment is not None:
            sup.add("enrichment", self.enrichment.worker)
        sup.add("summaries", self._summary_loop)
        sup.add("digest", self._digest_loop)
        sup.add("sweeper", self._sweep_loop)
        sup.add("catch_up", self._catch_up_loop)
        if self.snapshot is not None:
            sup.add("snapshot", self._snapshot_loop)
        if self.settings.retention.enabled:
            sup.add("retention", self._retention_loop)

    async def stop(self) -> None:
        await self.supervisor.stop()
        if isinstance(self.store, DurableStore):
            # Final drain can change mode after we join the bus tasks below.
            self.store.on_status = None
        for t in list(self._bg):
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        if self.snapshot is not None and self.running:
            try:
                await self.save_snapshot()
            except Exception as exc:  # shutdown must finish
                log.warning("snapshot.save_failed", error=type(exc).__name__)
        self.running = False
        try:
            await self.store.close()  # DurableStore: one last bounded drain, then Mongo closes
        except Exception as exc:  # shutdown must finish
            log.warning("store.close_failed", error=type(exc).__name__)
        await self.summary_service.aclose()
        if self.second_opinion is not None:
            await self.second_opinion.aclose()
        await self.providers.aclose()
        self.localdb.close()
        log.info("engine.stopped")

    # ================================================================ snapshot [O-25]
    async def snapshot_state(self) -> dict[str, Any]:
        now = self.clock.now()
        keys = [f"news:{p.name}" for p in [*self.providers.primaries, *self.providers.media]]
        keys += [PRICE_WATERMARK_KEY, "gates:arms", GAP_KEY]
        ingest = []
        if not isinstance(self.store, DurableStore):
            rejects = self.news_poller.reject_snapshot()
            if rejects is not None:
                ingest.append(rejects.model_dump(mode="json"))
        for k in keys:
            st = await self.store.get_ingest_state(k)
            if st is not None:
                ingest.append(st.model_dump(mode="json"))
        return {
            "book": self.book.to_snapshot(),
            "gates": self.gates.state_snapshot(),
            "latest": [v.model_dump(mode="json") for v in self.book.latest_views(now)],
            "ingest": ingest,
            "last_digest_at": None if self.last_digest_at is None else self.last_digest_at,
            "last_price_poll": self.last_price_poll,
            # A copy of the holds and resets: joined at the next start, never trusted alone.
            "history": {**(self._history_record() or {}), **(self._resets_record() or {})},
        }

    async def save_snapshot(self) -> None:
        if self.snapshot is not None:
            await self.snapshot.save(await self.snapshot_state())

    def _set_book(self, book: PriceBook) -> None:
        self.book = book
        self.price_service.book = book

    def _restore(self, data: dict[str, Any]) -> None:
        if data.get("book"):
            self._set_book(
                PriceBook.from_snapshot(
                    data["book"], self.calendar, self.settings, clock=self.clock
                )
            )
        if data.get("gates"):
            self.gates.restore(data["gates"])
        self._snapshot_history = data.get("history") or None
        if data.get("last_digest_at"):
            self.last_digest_at = datetime.fromisoformat(str(data["last_digest_at"]))
        if data.get("last_price_poll"):
            self.last_price_poll = datetime.fromisoformat(str(data["last_price_poll"]))
        log.info("engine.snapshot_loaded", saved_at=data.get("saved_at"))

    async def _restore_prices(self, data: dict[str, Any]) -> None:
        """Expose local prices before warm-up, without queuing snapshot writes."""
        store = self.read_store
        for raw in data.get("latest") or []:
            price = LatestPrice.model_validate(raw)
            current = await store.latest(price.symbol)
            if current is None or current.as_of < price.as_of:
                await store.set_latest(price)

    async def _restore_rejects(self, data: dict[str, Any]) -> None:
        """Rejected future URLs go to the poller's memory at once [O-60(a)]."""
        for raw in data.get("ingest") or []:
            st = IngestState.model_validate(raw)
            if st.key == FUTURE_REJECTS_KEY:
                await self.news_poller.restore_rejects(st)

    async def _restore_ingest(self, data: dict[str, Any]) -> None:
        """Fill only missing keys locally once remote watermarks are known. Rejected future
        URLs were restored at start (``_restore_rejects``) and are not an ingest row."""
        store = self.read_store
        for raw in data.get("ingest") or []:
            st = IngestState.model_validate(raw)
            if st.key == FUTURE_REJECTS_KEY:
                continue
            if await store.get_ingest_state(st.key) is None:
                await store.set_ingest_state(st)

    async def _rehydrate_alerts(self, store: Store | None = None) -> None:
        """Expose log and snapshot alerts locally before Mongo reconciliation [O-38, O-41].
        ``store`` defaults to the engine's store (an explicit reload)."""
        if store is None:
            store = self.store
        found: dict[str, Alert] = {}
        first_seq: dict[str, int] = {}
        digested: dict[str, datetime] = {}
        last = self.event_log.last_seq()
        events = await self.event_log.since(max(0, last - REHYDRATE_EVENTS)) if last else []
        self._individual_pushes.clear()
        self._recovered_group_times.clear()
        for ev in events or []:
            if ev.type == "digest":
                try:
                    digest = Digest.model_validate(ev.payload)
                except ValueError:
                    continue
                for alert_id in digest.alert_ids:
                    digested.setdefault(alert_id, digest.created_at)
            if ev.type not in ALERT_EVENT_TYPES:
                continue
            try:
                a = original_alert(Alert.model_validate(ev.payload))
            except ValueError:
                continue
            first_seq.setdefault(a.id, ev.seq)
            if ev.type == "alert" and a.kind is AlertKind.MARKET_WIDE:
                # Mongo truncates the stored group to milliseconds. Use its
                # original push time for comparison with full-precision peers.
                self._recovered_group_times[a.id] = a.created_at
            self._record_push(ev.type, a)
            found[a.id] = a
        for a in [*self.gates.alerts.values(), *self.gates.story_alerts.values()]:
            # A same-rung observation can advance to the next session
            # without publishing a new event. Keep the newer snapshot.
            if a.id not in found or a.updated_at > found[a.id].updated_at:
                found[a.id] = a.model_copy(deep=True)
        rows = list(found.values())
        if isinstance(store, InMemoryStore):
            # Copies of one alert are joined there: members only one copy has stay [O-77].
            rows += [*self.gates.alerts.values(), *self.gates.story_alerts.values()]
        added = 0
        for a in rows:
            if a.seq is None and a.id in first_seq:
                a = a.model_copy(update={"seq": first_seq[a.id]})
            if await store.restore_alert(a):
                added += 1
        # Older logs may be the only local evidence of a digest after a crash.
        if isinstance(store, InMemoryStore):
            for alert_id, stamp in digested.items():
                row = store.alert_by_id(alert_id)
                if row is not None:
                    row.delivered["digest"] = stamp
                    await store.restore_alert(row)
        if isinstance(self.store, DurableStore) and store is self.store.hot:
            # A database from before the local alert cache starts with it empty.
            self.store.cache_alerts(a.id for a in [*found.values(), *self.gates.alerts.values()])
        if added:
            log.info("engine.alerts_rehydrated", added=added)

    async def _seed_closes(self, now: datetime) -> None:
        """Seed reference closes from stored regular-session provider 1d bars (P3 note)."""
        for sym in self.symbols:
            for bar in await self.store.bars(sym, BarRes.D1.value, now - SEED_CLOSE_LOOKBACK, now):
                if bar.session is Session.REGULAR:
                    try:
                        self.book.seed_close_bar(bar)
                    except ValueError:
                        continue

    # ================================================================ wake and catch-up
    def _request_catch_up(self, req: CatchUp) -> None:
        """A pending catch-up is kept (its gap starts at the same price watermark)."""
        self._closed_read |= req.gap_s >= CLOSED_READ_GAP_S
        if self._catchup is None:
            self._catchup = req
            self._catchup_retry_at = None
        self._catchup_event.set()

    async def _on_wake(self, ev: WakeEvent) -> None:
        self._request_catch_up(CatchUp(DigestReason.WAKE, ev.at, ev.gap_s))

    @property
    def catch_up_blocking(self) -> bool:
        """True while live polls must stand aside for a catch-up: only until it succeeds,
        fails ``CATCHUP_BLOCK_FAILURES`` times, or has been trying (online) for
        ``CATCHUP_BLOCK_S`` seconds; then the gap is retried in the background [D-02]."""
        return self._catchup is not None and self._catchup_gap is None

    async def process_catch_up(self) -> BackfillReport | None:
        """Run a pending wake, restart or reconnect catch-up. Call with the ingest lock held.

        While the network is down (the gate went offline during the fetch) the request
        stays pending and live polls stand aside, so gap items are never ingested as live
        news and the gap is never skipped [D-10, O-09, O-43]. Other errors retry with
        backoff (5 s doubling to 5 min); after 3 failures or 2 minutes of trying, live
        polling resumes (a ``catchup_failed`` status event names the gap), news watermarks
        jump past the gap, and the frozen gap is retried in the background, digest only."""
        await self.heartbeat.check()
        req = self._catchup
        if req is None or self.netgate.offline:
            return None
        now = self.clock.now()
        if self._catchup_retry_at is not None and now < self._catchup_retry_at:
            return None
        if self._catchup_first_try is None:
            self._catchup_first_try = now
        report = None
        gap = self._catchup_gap
        since = self.last_price_poll if gap is None else gap[0]
        if since is None and req.reason is not DigestReason.RESTART:
            since = self.started_at  # no price so far: the news of the gap is still wanted
        try:
            if gap is not None:
                report = await self.backfiller.run(gap[0], gap[1], detached=True)
                self.last_backfill = report
            elif since is not None and now - since > self.backfill_min_gap:
                if all(self.book.state(s, now).price is None for s in self.symbols):
                    # never had a price (no internet so far): a digest row needs one
                    async with self.netgate.cycle():
                        await self.price_poller.read(now, cross_check=True)
                report = await self.backfiller.run(since, now)
                self.last_backfill = report
            # the digest goes out before live polling judges the current state, so a
            # backfilled story is "digested" and cannot also push in the same minute [O-41]
            await self.digest_if_due(
                self.clock.now(),
                woke=req.reason in (DigestReason.WAKE, DigestReason.RECONNECT),
                restarted=req.reason is DigestReason.RESTART,
                reason=req.reason,
            )
        except BackfillOffline as exc:
            log.warning("engine.catch_up_offline", reason=req.reason.value, detail=str(exc))
            return None  # pending; the loops wait on the gate, then we run again
        except Exception as exc:
            await self._catch_up_failed(req, since, exc)
            return None
        self._catchup = None
        self._catchup_failures = 0
        self._catchup_retry_at = None
        self._catchup_first_try = None
        self._catchup_gap = None
        if report is not None and gap is None:
            # the gap is covered: the price watermark moves to the end of the backfill
            self.last_price_poll = report.until
        log.info("engine.caught_up", reason=req.reason.value, backfilled=report is not None)
        return report

    async def _catch_up_failed(self, req: CatchUp, since: datetime | None, exc: Exception) -> None:
        now = self.clock.now()
        self._catchup_failures += 1
        delay = min(CATCHUP_MAX_BACKOFF_S, 5.0 * 2 ** (self._catchup_failures - 1))
        self._catchup_retry_at = now + timedelta(seconds=delay)
        log.error(
            "engine.catch_up_failed",
            reason=req.reason.value,
            error=type(exc).__name__,
            detail=str(exc)[:300],
            retry_in_s=delay,
        )
        first = self._catchup_first_try or now
        too_long = (now - first).total_seconds() >= CATCHUP_BLOCK_S
        if self._catchup_gap is not None or not (
            self._catchup_failures >= CATCHUP_BLOCK_FAILURES or too_long
        ):
            return
        # stop blocking live polling: freeze the gap, move the news watermarks past it so
        # live polls never fetch gap items, and keep retrying the gap in the background
        gap_from = since or req.requested_at
        self._catchup_gap = (gap_from, now)
        for p in [*self.providers.primaries, *self.providers.media]:
            await self.backfiller.mark(p.name, now)
        await self.bus.publish(
            "status",
            {
                "kind": "catchup_failed",
                "reason": req.reason.value,
                "gap_from": gap_from.isoformat(),
                "gap_to": now.isoformat(),
                "failures": self._catchup_failures,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "retrying": True,
            },
        )

    async def _wait_catch_up(self) -> None:
        """While a catch-up is pending: wait for the network when it is down, else nap."""
        if self.netgate.offline:
            await self.netgate.wait_online()  # probes every 10 s [O-43]
        else:
            await self.clock.sleep(NAP_CHUNK_S)

    async def _catch_up_loop(self) -> None:
        """Runs catch-ups promptly even while the market is closed (pollers asleep). Woken
        by the wake detector, a reconnect or start-up, never by polling; retries until done."""
        while True:
            await self._catchup_event.wait()
            self._catchup_event.clear()
            while self._catchup is not None:
                async with self._lock:
                    await self.process_catch_up()
                if self._catchup is not None:
                    await self._wait_catch_up()

    async def _nap_until(self, t: datetime) -> None:
        """Sleep until ``t`` in chunks of <= 5 s [O-30]; return early on a wake."""
        while True:
            now = self.clock.now()
            if now >= t:
                return
            await self.clock.sleep(min(NAP_CHUNK_S, (t - now).total_seconds()))
            await self.heartbeat.check()
            if self.catch_up_blocking:
                return

    # ================================================================ prices
    async def _price_loop(self) -> None:
        while True:
            if self.netgate.offline:
                await self.netgate.wait_online()  # probes every 10 s [O-43]
                continue
            async with self._lock:
                await self.process_catch_up()
                pending = self.catch_up_blocking
                now = self.clock.now()
                if not pending and self.price_poller.due_now(now):
                    await self.poll_prices(now)
                elif not pending and self._closed_read_due(now):
                    quotes = await self.poll_prices(now, closed=True)
                    self._closed_read = not quotes
                    self._closed_read_at = now + CLOSED_READ_RETRY
            if pending:  # no live poll may jump the gap before it is backfilled
                await self._wait_catch_up()
                continue
            now = self.clock.now()
            nxt = self.price_poller.next_due(now)
            if not self.price_poller.due_now(now):  # a wake or a new day may need a read
                nxt = min(nxt, now + CLOSED_READ_RETRY)
            await self._nap_until(max(nxt, now + MIN_NAP))

    def _closed_read_due(self, now: datetime) -> bool:
        if self._closed_read_at is not None and now < self._closed_read_at:
            return False
        return self._closed_read or not all(self.book.settled(s, now) for s in self.symbols)

    async def poll_prices(self, now: datetime | None = None, *, closed: bool = False) -> list[Any]:
        """One price poll (one network-gate cycle), then evaluation of every ticker."""
        now = now or self.clock.now()
        async with self.netgate.cycle():
            if closed:
                quotes = await self.price_poller.read(now, cross_check=True)
            else:
                quotes = await self.price_poller.tick(now)
        if quotes:
            self.last_price_poll = now
            await self.store.set_ingest_state(
                IngestState(key=PRICE_WATERMARK_KEY, last_success=now, watermark=now)
            )
        await self.on_price_quotes(quotes, now)
        await self._publish_staleness(now)
        return quotes

    async def on_price_quotes(self, quotes: Sequence[Any], now: datetime | None = None) -> None:
        """After a poll: the work-start digest first (so 09:00 UK never sees a digest and an
        interrupt for the same story in the same minute, O-41), then ``observe`` every ticker
        (re-arming, P6a), then evaluate every ticker."""
        now = now or self.clock.now()
        await self.digest_if_due(now)
        self.observe_all(now)
        self._quoted.update(q.ticker for q in quotes)
        for sym in self.symbols:
            await self.gates.observe_persist(sym, self._states[sym], now, self.store)
        self._observe_initial_moves()
        for sym in self.symbols:
            self._ask_second_opinion(sym, now)
        for sym in self.symbols:
            await self.evaluate(sym, now)
        if not self._unreconciled and self.gates.release_answered_holds():
            self._save_history()

    def _observe_initial_moves(self) -> None:
        now = self.clock.now()
        if self._history_day != self.calendar.session_day(now):
            self._pending.clear()  # a new session day starts every ladder afresh
            self._unreconciled.clear()
            self._history_day = self.calendar.session_day(now)
        else:
            self._judge_first_quotes(now)
        self._save_history()

    def _judge_first_quotes(self, now: datetime) -> None:
        """Without history a move on the first quote could already have alerted: hold it
        up to its step [O-77]. A hold ends only in ``AlertGates.apply_reset``."""
        for sym in sorted(self._pending & self._quoted):
            # a snapshot price is not a first quote: only a live one is judged
            state = self._states[sym]
            move = state.move_day
            if move is None or state.ref_provisional:
                continue
            # At or over the re-arm level is not a reset in normal running either: a
            # step alerted before the loss may still stand, so the first one is held.
            rung = self.gates.rung_of(move)
            if not rung and abs(move) >= self.gates.rearm:
                rung = self.gates.first_rung
            direction = "up" if move > 0 else "down"
            if rung:
                since = state.observed_at or now
                self.gates.merge_history(
                    self.calendar.session_day(now),
                    holds=[(sym, direction, rung, since)],
                )
                log.warning(
                    "engine.initial_move_held",
                    ticker=sym,
                    step=rung,
                    move=round(move, 3),
                    reason="no local or Mongo history; may already have alerted",
                    until="Mongo returns with its alert, or a live quote under the re-arm level",
                )
            self._pending.discard(sym)

    def _recover_groups(self) -> None:
        if isinstance(self.store, DurableStore) and self.store.recovered_groups:
            for group in self.store.recovered_groups:
                self.gates.recover_group(group)
            self.store.recovered_groups.clear()

    def observe_all(self, now: datetime) -> dict[str, PriceState]:
        self._recover_groups()
        self._states = {sym: self.book.state(sym, now) for sym in self.symbols}
        return self._states

    async def _publish_staleness(self, now: datetime) -> None:
        for sym in self.symbols:
            st = self._states.get(sym)
            if st is None or st.price is None:
                continue
            stale = st.freshness is not Freshness.FRESH
            if self._stale.get(sym, False) != stale:
                self._stale[sym] = stale
                await self.bus.publish(
                    "status",
                    {"kind": "staleness", "ticker": sym, "stale": stale, "at": now.isoformat()},
                )

    # ================================================================ news
    async def _news_loop(self) -> None:
        while True:
            now = self.clock.now()
            if not self.netgate.offline:
                rejects = None
                try:
                    async with self._lock:
                        await self.process_catch_up()
                        if not self.catch_up_blocking:  # gap news is backfill, never live
                            now = self.clock.now()
                            async with self.netgate.cycle():
                                articles, rejects = await self.news_poller.poll(now)
                            gap, articles = self.news_poller.split_gap(articles)
                            await self.heartbeat.check()
                            if self.catch_up_blocking:
                                # the laptop slept during this poll: what it brought is news
                                # from the gap, for the digest of the catch-up that is next
                                await self.backfiller.gap_news([*gap, *articles], self.clock.now())
                            else:
                                await self.backfiller.late_news(gap, now)
                                await self.on_news(articles, now)
                    if self.enrichment is not None:
                        self.enrichment.schedule_rechecks(now)
                finally:
                    # Save outside the lock even if shutdown interrupted delivery.
                    await self.news_poller.save_rejects(rejects)
            now = self.clock.now()
            if self.netgate.offline:
                nxt = now + timedelta(seconds=NAP_CHUNK_S)  # the price loop probes
            else:
                nxt = min(self.news_poller.next_due(now), now + NEWS_MAX_NAP)
                nxt = max(nxt, now + MIN_NAP)  # never spin
            await self._nap_until(nxt)

    async def on_news(
        self,
        articles: Sequence[Article],
        now: datetime | None = None,
        *,
        is_backfill: bool = False,
        divert: Divert | None = None,
    ) -> list[GateResult]:
        """Cluster new articles, then evaluate every ticker whose stories changed."""
        if not articles:
            return []
        now = now or self.clock.now()
        updates = await self.clusterer.ingest(articles)
        out: list[GateResult] = []
        if not is_backfill:  # all questions leave together, so their waits do not add up
            for sym in sorted({u.story.ticker for u in updates} & set(self.symbols)):
                self._ask_second_opinion(sym, now)
        for sym in sorted({u.story.ticker for u in updates}):
            if sym in self.symbols:
                out += await self.evaluate(sym, now, is_backfill=is_backfill, divert=divert)
        return out

    async def _on_enriched(self, story: Story, articles: list[Article]) -> None:
        async with self._lock:
            updates = await self.clusterer.attach(story.id, articles)
            if updates:
                await self.evaluate(story.ticker, self.clock.now())

    # ================================================================ second opinion [O-96]
    def _ask_second_opinion(self, ticker: str, now: datetime) -> list[Ask]:
        """Ask Claude about this ticker's unclear stories. Returns the questions an interrupt
        at a flat price has to wait for; the others land in ``_on_second_opinion``."""
        if self.second_opinion is None:
            return []
        ps = self.book.state(ticker, now)
        stories = self.clusterer.stories(ticker)
        waits = []
        for s in stories:
            if s.status is not StoryStatus.OPEN:
                continue
            moved = None if ps.freshness is Freshness.DEAD else move_since_news(s, ps.price)
            urgent = (
                self.settings.alerts.critical_news_interrupts
                and judge(s, self.settings, stories).critical
                and abs(moved or 0.0) < self.settings.price.early_bar_pct
                and not any(
                    a.story_id == s.id and a.tier is Tier.INTERRUPT
                    for a in self.gates.story_alerts.values()
                )
            )
            ask = self.second_opinion.ask(s, self.clusterer.members(s.id), urgent=urgent)
            if ask is not None and urgent:
                waits.append(ask)
        return waits

    async def _on_second_opinion(self, story_id: str, ticker: str) -> None:
        async with self._lock:
            if await self.clusterer.reconsider(story_id):
                await self.evaluate(ticker, self.clock.now())

    # ================================================================ evaluate
    async def _fill_first_seen(self, stories: Sequence[Story]) -> None:
        """``story.first_seen_price`` from the price history at ``first_seen``; re-resolved
        when ``first_seen`` moves earlier [O-35, O-62, P6b note]."""
        for s in stories:
            seen_for = self._fsp_at.get(s.id)
            if s.first_seen_price is not None and seen_for in (None, s.first_seen):
                self._fsp_at[s.id] = s.first_seen
                continue
            p = self.book.price_at(s.ticker, s.first_seen)
            if p is None or p <= 0:
                continue
            await self.clusterer.set_first_seen_price(s.id, p)
            s.first_seen_price = p
            self._fsp_at[s.id] = s.first_seen

    async def evaluate(
        self,
        ticker: str,
        now: datetime | None = None,
        *,
        is_backfill: bool = False,
        divert: Divert | None = None,
    ) -> list[GateResult]:
        """The decision table and the gates for one ticker (ARCH 10.2, 10.3)."""
        now = now or self.clock.now()
        self._recover_groups()
        ticker = ticker.upper()
        if self.second_opinion is not None and not is_backfill:
            waits = self._ask_second_opinion(ticker, now)
            await self.second_opinion.wait(waits)
            for ask in waits:
                if ask.answered:
                    await self.clusterer.reconsider(ask.story_id)
        ps = self.book.state(ticker, now)
        self._states[ticker] = ps
        stories = self.clusterer.stories(ticker)
        open_ = [s for s in stories if s.status is StoryStatus.OPEN]
        await self._fill_first_seen(open_)
        by_id = {s.id: s for s in stories}
        out: list[GateResult] = []
        not_cause = self._rejected_causes(ticker)
        for c in self.decider.evaluate(ticker, now, ps, stories, not_cause=not_cause):
            held = self.gates.standing_level(ticker, "up" if (c.move_day or 0) > 0 else "down")
            if (
                held
                and c.kind is AlertKind.PRICE_ONLY
                and c.ladder_level is not None
                and c.ladder_level <= held
            ):
                continue  # this step may already have alerted before the loss [O-77]
            # Only the step present on the first quote is held. A higher step, or one on
            # the other side, is seen being crossed between two live quotes: it always
            # alerts, with known or unknown history, accepting that it may repeat an alert
            # sent before the local state was lost [O-77, Devin run, not confirmed by Danny].
            if is_backfill:
                c = c.with_(is_backfill=True)
            if divert is not None and divert(c):
                continue
            out.append(await self.submit(c, now, by_id.get(c.story_id or "")))
        await self._confirm_causes(open_, now)
        if self.enrichment is not None and not is_backfill:
            for s in open_:
                self.enrichment.submit(s, judge(s, self.settings, stories).n, ps)
        return out

    async def _confirm_causes(self, stories: Sequence[Story], now: datetime) -> None:
        """The story a price step names was confirmed since: "Possible cause (1 outlet)" is no
        longer true. A new label on the same alert, once, never a push [O-97]. It does not
        wait for the next step: the price may have come back in the meantime."""
        sure = {s.id: s for s in stories if grade(s) is Cause.LIKELY}
        for row in list(self.gates.story_alerts.values()):
            story = sure.get(row.story_id or "")
            if (
                story is None
                or row.cause is not Cause.POSSIBLE
                or row.ladder_level is None
                or now - row.created_at > CAUSE_WINDOW
            ):
                continue
            row = self.gates.alerts.get(row.id, row)
            row.cause, row.reason = Cause.LIKELY, confirmed_text(row.reason)
            row.corroboration, row.updated_at = story.corroboration, now
            self.gates.story_alerts[row.id] = row
            await self._updated(row)

    def _rejected_causes(self, ticker: str) -> set[str]:
        """Stories Claude read for a price step and found no catalyst in: another story may
        take their place [O-81]."""
        return {
            a.story_id
            for a in self.gates.story_alerts.values()
            if a.story_id is not None
            and ticker in a.tickers
            and a.ladder_level is not None
            and a.reason_status is ReasonStatus.NO_CATALYST
        }

    async def submit(
        self, c: AlertCandidate, now: datetime, story: Story | None = None
    ) -> GateResult:
        """Gates (with the store dedupe backstop), then compose and publish."""
        if story is None and c.story_id is not None:
            story = next((s for s in self.clusterer.stories(c.ticker) if s.id == c.story_id), None)
        res = await self.gates.submit(c, now, self.store)
        if res.alert is None:
            return res
        if res.action == "new":
            await self._on_new(res.alert, c, story, now)
        elif res.action == "update":
            await self._on_update(res.alert, c, story, now, res.cause_changed)
        return res

    async def _articles_for(self, story: Story) -> list[Article]:
        ids = set(story.article_ids)
        arts = await self.store.recent_articles(
            story.ticker, story.first_seen - STORY_ARTICLE_LOOKBACK
        )
        return [a for a in arts if a.id in ids]

    async def _compose(
        self, alert: Alert, c: AlertCandidate, story: Story | None, now: datetime
    ) -> Alert | None:
        """Fill the reason slot (numbers stay the gates'); Claude only for pushed tiers [O-28],
        and for a price step only when its story could be the cause at all [O-80]."""
        if alert.kind is AlertKind.MARKET_WIDE or story is None:
            return None
        articles = await self._articles_for(story)
        needs = c.needs_summary and alert.tier in PUBLISHED_TIERS and not alert.is_backfill
        if alert.ladder_level is not None and story.event_type not in NAMED_TYPES:
            needs = False
        cand = c.with_(
            tier=alert.tier,
            kind=alert.kind,
            story_id=alert.story_id,
            ladder_level=alert.ladder_level,
            arm=alert.arm,
            direction=alert.direction,
            needs_summary=needs,
            tickers=tuple(alert.tickers),
        )
        composed = await self.composer.compose(cand, story, articles)
        alert.reason = composed.reason
        alert.reason_status = composed.reason_status
        alert.sources = composed.sources
        alert.url = composed.url
        if alert.corroboration is None:
            alert.corroboration = story.corroboration
        name_cause(alert, story, now)
        return composed

    def _record_push(self, event_type: str, row: Alert) -> None:
        # A sequence can originate from an update. Keep the displayed crossing
        # from the actual push, independent of subsequent edits to the gate row.
        if (
            event_type == "alert"
            and row.tier is Tier.INTERRUPT
            and row.kind is not AlertKind.MARKET_WIDE
            and row.ladder_level is not None
        ):
            self._individual_pushes.append(row.model_copy(deep=True))

    async def _publish(self, alert: Alert, type_: str) -> None:
        created_at = self._recovered_group_times.get(alert.id, alert.created_at)
        earlier = (row for row in self._individual_pushes if row.created_at <= created_at)
        shown = present_event(alert, earlier, self.settings)
        ev = await self.bus.publish(type_, shown.model_dump(mode="json"))
        self._record_push(ev.type, shown)
        if alert.seq is None:
            alert.seq = ev.seq
            await self._write(alert)

    async def _write(self, alert: Alert) -> None:
        try:
            await self.store.update_alert(alert)
        except KeyError:
            log.warning("engine.alert_missing", alert_id=alert.id)

    async def _on_new(
        self, alert: Alert, c: AlertCandidate, story: Story | None, now: datetime
    ) -> None:
        composed = await self._compose(alert, c, story, now)
        named = next(
            (s for s in self.clusterer.stories(c.ticker) if s.id == c.cause_story_id), None
        )
        if story is None and named is not None and alert.kind is AlertKind.PRICE_ONLY:
            # a 2.5% digest row names the open story in the same words, and does not own it:
            # the story keeps its own alert, and the link is there
            alert.reason, alert.reason_status = named.headline, ReasonStatus.UNSUMMARISED
            name_cause(alert, named, now)
        alert.updated_at = now
        await self._write(alert)
        self._fingerprints[alert.id] = _fingerprint(alert)
        if alert.is_backfill:
            return  # backfilled rows reach Danny through the wake digest only [D-10, O-09]
        if alert.tier is Tier.INTERRUPT:
            await self._publish(alert, "alert")
        elif alert.tier is Tier.DIGEST_PRIORITY:
            await self._publish(alert, "alert_deferred")
        if (
            story is not None
            and composed is not None
            and composed.reason_status is ReasonStatus.UNSUMMARISED
        ):
            # a summary that missed the 8 s deadline may still land: patch it then
            self._spawn(self._late_patch(alert, composed, story))

    async def _late_patch(self, alert: Alert, composed: Alert, story: Story) -> None:
        """A summary that missed the 8 s deadline patches the alert when it lands."""
        patched = await self.composer.late_patch(composed)
        if patched is None:
            return
        # A deferred upgrade may have replaced the row while the summary was in flight.
        alert = self.gates.alerts.get(alert.id, alert)
        if alert.story_id != story.id:
            return  # a better cause replaced this one while Claude was reading [O-81]
        # as the story is now: it may have been confirmed since
        live = self.clusterer.stories(story.ticker)
        story = next((s for s in live if s.id == story.id), story)
        alert.reason, alert.reason_status = patched.reason, patched.reason_status
        alert.updated_at = self.clock.now()
        name_cause(alert, story, alert.updated_at)
        await self._updated(alert)

    async def _on_update(
        self,
        alert: Alert,
        c: AlertCandidate,
        story: Story | None,
        now: datetime,
        cause_changed: bool = False,
    ) -> None:
        first_cause = (
            alert.reason_status is ReasonStatus.NO_CATALYST and alert.kind is AlertKind.PRICE_ONLY
        )
        if story is not None and alert.story_id == story.id and (cause_changed or first_cause):
            # the cause arrived for a price-only alert: same alert, new reason [O-15]
            await self._compose(alert, c, story, now)
            alert.updated_at = now
        await self._updated(alert)

    async def _updated(self, alert: Alert) -> None:
        fp = _fingerprint(alert)
        if self._fingerprints.get(alert.id) == fp:
            return
        self._fingerprints[alert.id] = fp
        await self._write(alert)
        if alert.tier in PUBLISHED_TIERS and not alert.is_backfill:
            await self._publish(alert, "alert_updated")

    # ================================================================ summaries sweeper
    async def sweep_summaries(self, now: datetime | None = None) -> int:
        """Re-summarise pushed alerts from the last 2 h that shipped with the fallback reason,
        once the summariser's breaker lets calls through (ARCH 16). Returns alerts patched."""
        now = now or self.clock.now()
        svc = self.summary_service
        if svc.primary is None or svc.disabled_reason is not None:
            return 0
        if self._summariser_open():
            return 0
        patched = 0
        retry_after = timedelta(minutes=self.settings.summariser.resummarise_after_min)
        rows = await self.store.alerts(
            since=now - SUMMARY_SWEEP_LOOKBACK, tiers=PUBLISHED_TIERS, limit=1000
        )
        for a in rows:
            if a.reason_status is not ReasonStatus.UNSUMMARISED or a.story_id is None:
                continue
            if a.is_backfill:
                continue
            # one retry per alert every ``resummarise_after_min`` (10 min): a summariser
            # that is still down must not burn the per-story budget (3/day) in a minute
            tried = self._summary_tried.get(a.id, a.created_at)
            if now - tried < retry_after:
                continue
            if self._summariser_open():
                break  # it failed again during this sweep: try later
            self._summary_tried[a.id] = now
            story = await self.store.get_story(a.story_id)
            if story is None:
                continue
            articles = await self._articles_for(story)
            if not articles or (a.ladder_level is not None and a.cause is Cause.NONE):
                continue  # nothing Claude could name as the cause of this step [O-80]
            req = self.composer.build_request(_RowCandidate(a), story, articles, None)
            result = await self.summary_service.summarise(req)
            if not result.is_model_output:
                continue
            a.reason, a.reason_status = result.reason, result.status
            a.updated_at = now
            name_cause(a, story, now)
            for live in (self.gates.alerts.get(a.id), self.gates.story_alerts.get(a.id)):
                if live is not None:
                    live.reason, live.reason_status, live.cause = a.reason, a.reason_status, a.cause
            await self._updated(a)
            patched += 1
        return patched

    def _summariser_open(self) -> bool:
        return self.summary_service.breaker.state is BreakerState.OPEN

    async def _summary_loop(self) -> None:
        while True:
            await self._nap_until(self.clock.now() + SUMMARY_SWEEP_EVERY)
            async with self._lock:
                await self.sweep_summaries()

    # ================================================================ digest [D-10, O-32, O-47]
    def _digest_since(self, now: datetime) -> datetime:
        # As far back as a catch-up reads: its rows carry the time of the news, and another
        # digest check may have run between the wake and the catch-up. Delivered rows are stamped.
        # Not past the rows kept in memory: the price loop asks this, and it never waits for
        # Mongo. Only after days away does the last digest reach further back than that.
        base = self.last_digest_at or now
        hot = timedelta(hours=self.settings.storage.hot_window_h)
        return min(base - timedelta(days=1), now - min(self.backfiller.cap, hot))

    async def build_digest(self, reason: str | DigestReason) -> Digest:
        now = self.clock.now()
        digest = await self.digest_builder.build(reason, self._digest_since(now), now, now)
        self.last_digest_at = now
        if digest.items:
            await self.bus.publish("digest", digest.model_dump(mode="json"))
        return digest

    async def digest_if_due(
        self,
        now: datetime,
        *,
        woke: bool = False,
        restarted: bool = False,
        reason: DigestReason | None = None,
    ) -> Digest | None:
        pending = await self.digest_builder.pending_count(self._digest_since(now), now)
        due = self.digest_builder.due(now, self.last_digest_at, pending, woke, restarted)
        if due is not None and reason is DigestReason.RECONNECT:
            due = reason.value
        if due is None:
            if (
                self.quiet.is_quiet(now)
                or self.last_digest_at is None
                or not self.quiet.work_start_crossed(self.last_digest_at, now)
            ):
                return None
            # a new work window: rows of the last one that nothing delivered yet count too,
            # such as an alert held back by a cap [O-82]
            if await self.digest_builder.pending_count(self._digest_since(now), now, every=True):
                if woke or restarted:
                    # these did not wait for a wake: the next check (within 30 s) sends them
                    # as the work-start digest, late because the laptop was asleep
                    return None
                due = DigestReason.WORK_START.value
            else:  # nothing pending: still move the work-start marker past today's 09:00
                self.last_digest_at = now
                return None
        return await self.build_digest(due)

    async def _digest_loop(self) -> None:
        while True:
            await self._nap_until(self.clock.now() + DIGEST_CHECK_EVERY)
            async with self._lock:
                await self.digest_if_due(self.clock.now())

    # ================================================================ maintenance
    async def _sweep_loop(self) -> None:
        while True:
            await self._nap_until(self.clock.now() + SWEEP_EVERY)
            async with self._lock:
                now = self.clock.now()
                await self.clusterer.sweep(now)
                live = {s.id for s in self.clusterer.stories() if s.status is StoryStatus.OPEN}
                for alert_id in self.gates.prune(now, live):
                    self._fingerprints.pop(alert_id, None)

    async def _snapshot_loop(self) -> None:
        every = timedelta(seconds=self.settings.storage.snapshot_interval_s)
        while True:
            await self._nap_until(self.clock.now() + every)
            await self.save_snapshot()

    def _prune_recordings(self, today: date) -> None:
        """Prune UTC recordings. Summaries follow the six-month T4 rule [O-74]."""
        root = Path(self.settings.app.recordings_dir)
        if not root.is_dir():
            return
        cutoff = today - timedelta(days=self.settings.retention.recordings_days)
        summary_cutoff = today - TIER_AGES[4]
        for folder in root.iterdir():
            try:
                day = date.fromisoformat(folder.name)
            except ValueError:
                continue
            if (
                day.isoformat() != folder.name
                or day >= max(cutoff, summary_cutoff)
                or folder.is_symlink()
            ):
                continue
            if not folder.is_dir():
                continue
            removed = False
            for path in folder.iterdir():
                name = path.name.removesuffix(".gz")
                raw = name.endswith(".jsonl") and name.removesuffix(".jsonl") in PROVIDER_HOSTS
                if not (
                    (raw and day < cutoff) or (name == "summaries.jsonl" and day < summary_cutoff)
                ):
                    continue
                if path.is_file() and not path.is_symlink():
                    path.unlink()
                    removed = True
            if removed and not any(folder.iterdir()):
                folder.rmdir()

    async def _retention_loop(self) -> None:
        """Retention at start and every ``retention.interval_min`` (ARCH 15, D-12). A failed
        run is logged and retried next time; rollups and compaction catch up by design."""
        every = timedelta(minutes=self.settings.retention.interval_min)
        while True:
            try:
                await self.retention.run(self.clock.now())
            except Exception as exc:
                log.warning("retention.failed", error=type(exc).__name__, detail=str(exc)[:200])
            if self.prune_recordings:
                try:
                    self._prune_recordings(self.clock.now().date())
                except OSError as exc:
                    log.warning("recordings.prune_failed", error=type(exc).__name__)
            await self._nap_until(self.clock.now() + every)

    # ================================================================ health
    async def health(self) -> dict[str, Any]:
        now = self.clock.now()
        providers = [s.model_dump(mode="json") for s in self.price_chain.status()]
        providers += [s.model_dump(mode="json") for s in self.news_chain.status()]
        for p in self.providers.primaries:
            st = await self.read_store.get_ingest_state(f"news:{p.name}")
            providers.append(
                {
                    "name": p.name,
                    "kind": "news_primary",
                    "enabled": bool(p.capabilities),
                    "disabled_reason": getattr(p, "disabled_reason", None),
                    "last_ok": None if st is None or st.last_success is None else st.last_success,
                    "consecutive_failures": 0 if st is None else st.consecutive_failures,
                    "last_error": None if st is None else st.last_error,
                }
            )
        tickers = []
        stale_any = False
        for sym in self.symbols:
            s = self.book.state(sym, now)
            stale = s.price is None or s.freshness is not Freshness.FRESH
            stale_any = stale_any or stale
            tickers.append(
                {
                    "symbol": sym,
                    "freshness": s.freshness.value if s.price is not None else "none",
                    "stale": stale,
                    "age_s": s.age_s,
                    "provider": s.provider,
                }
            )
        breakers_open = any(p.get("breaker") not in (None, "closed") for p in providers)
        svc = self.summary_service
        budget = svc.budget
        wake = self.heartbeat.last_wake
        try:
            store_ok = await self.store.ping()
        except Exception:
            store_ok = False
        return {
            "version": __version__,
            "now": now,
            "next_session_change": self.calendar.next_session_change(now),
            "started_at": self.started_at,
            "uptime_s": None
            if self.started_at is None
            else (now - self.started_at).total_seconds(),
            "degraded": self.netgate.offline or stale_any or breakers_open or not store_ok,
            "network": {
                "offline": self.netgate.offline,
                "offline_since": self.netgate.offline_since,
            },
            "heartbeat": {
                "last_beat": self.heartbeat.last_beat,
                "healthy": self.heartbeat.healthy(now),
                "last_wake_gap_s": None if wake is None else round(wake.gap_s, 1),
                "last_wake_at": None if wake is None else wake.at,
            },
            "providers": providers,
            "tickers": tickers,
            "store": self._store_status(store_ok),
            # Price-only steps waiting for Mongo history, as the signed ladder level.
            "held_moves": self._held_moves(),
            "price_alerts": self._price_alerts(now),
            "embedder": self.clusterer.embedder.name,
            "summariser": {
                "enabled": svc.primary is not None and svc.disabled_reason is None,
                "disabled_reason": svc.disabled_reason,
                "breaker": svc.breaker.state.value,
                "unsummarised_fallbacks": svc.unsummarised_fallbacks,
                "calls_today": None if budget is None else budget.calls_today(),
                "spend_today_usd": None if budget is None else round(budget.usd_today(), 4),
                "spend_month_usd": None if budget is None else round(budget.usd_month(), 4),
            },
            "second_opinion": {"enabled": False, "disabled_reason": "config"}
            if self.second_opinion is None
            else self.second_opinion.status(),
            "supervisor": {"alive": self.supervisor.alive(), "children": self.supervisor.status()},
            "bus": {
                "last_seq": self.bus.last_seq,
                "subscribers": self.bus.subscribers,
                "dropped": self.bus.dropped,
            },
            "last_price_poll": self.last_price_poll,
            "last_digest_at": self.last_digest_at,
            "last_backfill": None if self.last_backfill is None else self.last_backfill.as_dict(),
        }

    def _store_status(self, ok: bool) -> dict[str, Any]:
        if isinstance(self.store, DurableStore | LocalStore):
            return self.store.status()
        return {"mode": "memory", "ok": ok, "outbox_depth": 0}

    def alive(self) -> bool:
        """``/healthz``: heartbeat within 3 ticks and the supervisor alive."""
        return self.supervisor.alive() and self.heartbeat.healthy()


class _ComposerBook:
    """The engine's current PriceBook through the composer's ``PriceBookLike`` lens (the
    book object is replaced when a snapshot is restored)."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def state(self, ticker: str) -> PriceStateLike | None:
        s = self.engine.book.state(ticker)
        if s.price is None or s.ref_price is None:
            return None
        return cast(PriceStateLike, s)


@dataclass(frozen=True)
class _RowCandidate:
    """A stored alert seen through the composer's ``CandidateLike`` lens (sweeper)."""

    alert: Alert

    @property
    def tier(self) -> Tier:
        return self.alert.tier

    @property
    def priority(self) -> int:
        return self.alert.priority

    @property
    def kind(self) -> AlertKind:
        return self.alert.kind

    @property
    def ticker(self) -> str:
        return self.alert.tickers[0]

    @property
    def story_id(self) -> str | None:
        return self.alert.story_id

    @property
    def session_day(self) -> date:
        return self.alert.session_day

    @property
    def move_day(self) -> float | None:
        return self.alert.move_pct

    @property
    def ref_price(self) -> float:
        return self.alert.ref_price

    @property
    def ref_time(self) -> datetime | None:
        return self.alert.ref_time

    @property
    def move_since_news(self) -> float | None:
        return self.alert.move_since_news_pct

    @property
    def news_ref_price(self) -> float | None:
        return self.alert.news_ref_price

    @property
    def news_ref_time(self) -> datetime | None:
        return self.alert.news_ref_time

    @property
    def ladder_level(self) -> int | None:
        return self.alert.ladder_level

    @property
    def confidence(self) -> Any:
        return self.alert.confidence

    @property
    def corroboration(self) -> Any:
        return self.alert.corroboration

    @property
    def price_stale(self) -> bool:
        return self.alert.price_stale

    @property
    def needs_summary(self) -> bool:
        return True

    @property
    def score(self) -> float | None:
        return self.alert.score


def _holds_of(record: dict[str, Any]) -> list[tuple[str, str, int, datetime]]:
    try:
        return [
            (str(sym), str(d), int(level), datetime.fromisoformat(since))
            for sym, dirs in (record.get("holds") or {}).items()
            for d, (level, since) in dirs.items()
        ]
    except (ValueError, TypeError, AttributeError):
        log.warning("engine.initial_moves_unreadable")
        return []


def _resets_of(record: dict[str, Any]) -> list[tuple[str, datetime]]:
    try:
        resets = (record.get("resets") or {}).items()
        return [(str(sym), datetime.fromisoformat(at)) for sym, at in resets]
    except (ValueError, TypeError, AttributeError):
        log.warning("engine.initial_moves_unreadable")
        return []
