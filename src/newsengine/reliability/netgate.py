"""Network gate: "every provider failed to connect" means we are offline (ARCH 6) [O-43].

Without this, a laptop on a train would trip every provider's breaker and then sit out the
cooldowns after the Wi-Fi came back. Instead:

1. A *cycle* is one round of polling across all chains (``async with gate.cycle():``). Each
   chain reports every attempt to the gate. A chain call made outside a cycle is a cycle of
   its own.
2. ``observe_cycle(results)``: if EVERY attempt in the cycle failed with a connect/DNS error
   AND those attempts span at least ``min_hosts`` different hosts (default 2; providers on one
   host, like finnhub and finnhub_news, count once via ``hosts``), the gate goes offline,
   emits one ``offline`` status event, and rolls back the breaker failures (and quota) those
   attempts recorded. Otherwise the failures stand: one blocked host trips that provider's
   breaker and never toggles the gate.
3. While offline, chains raise :class:`Offline` without touching breakers, quotas or
   failure counters. ``wait_online()`` runs one cheap probe every ``probe_interval_s``
   (10 s, chunked sleeps); the first success flips the gate back, emits one ``online``
   event, and polling resumes at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from newsengine.clock import Clock, sleep_until
from newsengine.logging import get_logger
from newsengine.reliability.errors import TransientError

log = get_logger(__name__)

StatusCallback = Callable[[str, dict[str, Any]], None]
Probe = Callable[[], Awaitable[object]]
AttemptResult = tuple[str, Exception | None]


def is_connect_error(exc: BaseException | None) -> bool:
    return isinstance(exc, TransientError) and exc.is_connect


@dataclass
class _Cycle:
    results: list[AttemptResult] = field(default_factory=list)
    undo: list[Callable[[], None]] = field(default_factory=list)


_current: ContextVar[_Cycle | None] = ContextVar("newsengine_netgate_cycle", default=None)


class NetworkGate:
    def __init__(
        self,
        clock: Clock,
        bus_cb: StatusCallback | None = None,
        probe: Probe | None = None,
        probe_interval_s: float = 10.0,
        *,
        min_hosts: int = 2,
        hosts: Mapping[str, str] | None = None,
    ) -> None:
        if min_hosts < 1:
            raise ValueError("min_hosts must be at least 1")
        self.min_hosts = min_hosts
        self._hosts = dict(hosts or {})
        self._clock = clock
        self._bus_cb = bus_cb
        self._probe = probe
        self.probe_interval_s = probe_interval_s
        self.offline = False
        self.offline_since: datetime | None = None
        self.allow_trial = False  # set by wait_online() when there is no probe
        self._lock: asyncio.Lock | None = None

    # ------------------------------------------------------------ cycles
    @asynccontextmanager
    async def cycle(self) -> AsyncIterator[None]:
        """Group chain calls into one cycle; observed when the block exits."""
        cyc = _Cycle()
        token = _current.set(cyc)
        try:
            yield
        finally:
            _current.reset(token)
            self._finish(cyc)

    def blocks(self) -> bool:
        """Should chains refuse to call out right now (raise :class:`Offline`)?"""
        return self.offline and not self.allow_trial

    def in_cycle(self) -> bool:
        return _current.get() is not None

    def note(self, provider: str, exc: Exception | None, undo: Callable[[], None] | None) -> None:
        """A chain reports one attempt. ``undo`` reverses the breaker failure it recorded, and
        is only kept for connect errors (the only kind the gate may forgive)."""
        cyc = _current.get()
        if cyc is None:  # standalone call: a one-attempt cycle would be wrong, see chain.call
            raise RuntimeError("note() outside a cycle")
        cyc.results.append((provider, exc))
        if undo is not None and is_connect_error(exc):
            cyc.undo.append(undo)

    def _finish(self, cyc: _Cycle) -> None:
        went_offline = self.observe_cycle(cyc.results)
        if went_offline:
            for undo in reversed(cyc.undo):
                undo()

    def observe_cycle(self, results: Sequence[AttemptResult]) -> bool:
        """Judge one cycle. Returns True if the cycle was all connect errors (the gate is then
        offline and the cycle's breaker failures are rolled back)."""
        self.allow_trial = False
        if not results:
            return False
        if all(is_connect_error(exc) for _, exc in results):
            if self.offline:
                return True  # still offline; nothing this cycle counts against providers
            distinct = {self._hosts.get(name, name) for name, _ in results}
            if len(distinct) >= self.min_hosts:
                self._set_offline(len(results))
                return True
            return False  # one host unreachable: a provider problem, let its breaker count
        if any(exc is None for _, exc in results) and self.offline:
            self._set_online("cycle")
        return False

    # ------------------------------------------------------------ transitions
    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self._bus_cb is not None:
            self._bus_cb(kind, payload)

    def _set_offline(self, attempts: int) -> None:
        self.offline = True
        self.offline_since = self._clock.now()
        log.warning("network.offline", attempts=attempts)
        self._emit("offline", {"since": self.offline_since.isoformat(), "attempts": attempts})

    def _set_online(self, via: str) -> None:
        since = self.offline_since
        self.offline = False
        self.offline_since = None
        now = self._clock.now()
        down_s = (now - since).total_seconds() if since else 0.0
        log.info("network.online", via=via, down_s=down_s)
        self._emit("online", {"at": now.isoformat(), "down_s": down_s, "via": via})

    # ------------------------------------------------------------ recovery
    async def probe_once(self) -> bool:
        """One cheap probe; any exception or falsy answer means still offline."""
        if self._probe is None:
            return False
        try:
            return bool(await self._probe())
        except Exception:
            return False

    async def wait_online(self) -> None:
        """Return once the network is back. Only one caller probes; the rest wait their turn
        on the lock and then see ``offline is False``."""
        if not self.offline:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            while self.offline:
                if await self.probe_once():
                    self._set_online("probe")
                    return
                if self._probe is None:
                    # nothing to probe with: after one interval let the next cycle through as
                    # the probe (a success there flips the gate online)
                    await sleep_until(
                        self._clock, self._clock.now() + timedelta(seconds=self.probe_interval_s)
                    )
                    self.allow_trial = True
                    return
                await sleep_until(
                    self._clock, self._clock.now() + timedelta(seconds=self.probe_interval_s)
                )
