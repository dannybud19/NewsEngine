"""Our own circuit breaker on the injected Clock (ARCH 6) [O-08, O-26].

CLOSED -> OPEN after ``fail_threshold`` consecutive failures, or at once on ``trip()`` (429,
auth, bad data). OPEN lasts the current cooldown (30 s, doubling up to 15 min) or the given
``Retry-After``. When it runs out the breaker is HALF_OPEN and lets exactly one probe through:
success closes it and resets the cooldown, failure re-opens it with the cooldown doubled.

A claimed probe always resolves: success closes, failure (stale data included, see the chain)
re-opens, and ``release_probe()`` hands the slot back when no verdict was reached (cancelled,
quota exhausted). So a half-open breaker can never get stuck.

``snapshot()`` / ``restore()`` let the network gate undo failures that turned out to be the
whole machine being offline [O-43].
"""

from __future__ import annotations

from dataclasses import dataclass

from newsengine.clock import Clock
from newsengine.models import BreakerState


@dataclass(frozen=True)
class BreakerSnapshot:
    state: BreakerState
    failures: int
    cooldown: float
    open_until: float
    probe_in_flight: bool


class CircuitBreaker:
    def __init__(
        self,
        clock: Clock,
        fail_threshold: int = 5,
        base_cooldown: float = 30.0,
        max_cooldown: float = 900.0,
    ) -> None:
        self._clock = clock
        self.fail_threshold = fail_threshold
        self.base_cooldown = base_cooldown
        self.max_cooldown = max_cooldown
        self._state = BreakerState.CLOSED
        self.failures = 0
        self.cooldown = base_cooldown
        self._open_until = 0.0
        self._probe_in_flight = False

    # ------------------------------------------------------------ state
    @property
    def state(self) -> BreakerState:
        if self._state is BreakerState.OPEN and self._clock.mono() >= self._open_until:
            self._state = BreakerState.HALF_OPEN
            self._probe_in_flight = False
        return self._state

    @property
    def open_for(self) -> float:
        """Seconds left before an OPEN breaker allows a probe (0 when not OPEN)."""
        if self.state is not BreakerState.OPEN:
            return 0.0
        return max(0.0, self._open_until - self._clock.mono())

    def allow(self) -> bool:
        """May a call go through now? In HALF_OPEN only the first caller gets the probe."""
        state = self.state
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    # ------------------------------------------------------------ outcomes
    def record_success(self) -> None:
        self._state = BreakerState.CLOSED
        self.failures = 0
        self.cooldown = self.base_cooldown
        self._probe_in_flight = False

    def record_failure(self) -> None:
        if self.state is BreakerState.HALF_OPEN:
            self.cooldown = min(self.cooldown * 2, self.max_cooldown)
            self._open(self.cooldown)
            return
        self.failures += 1
        if self._state is BreakerState.CLOSED and self.failures >= self.fail_threshold:
            self._open(self.cooldown)

    def trip(self, retry_after: float | None = None) -> None:
        """Open now: for ``retry_after`` seconds if given (a 429), else the current cooldown
        (doubling if it was already probing)."""
        self.failures += 1
        if retry_after is not None:
            self._open(max(0.0, retry_after))
            return
        if self.state is BreakerState.HALF_OPEN:
            self.cooldown = min(self.cooldown * 2, self.max_cooldown)
        self._open(self.cooldown)

    def release_probe(self) -> None:
        """Give back a claimed half-open probe without judging the provider (the attempt was
        cancelled or never made, e.g. quota ran out). The next caller may probe again."""
        self._probe_in_flight = False

    def trip_long(self) -> None:
        """Auth failures and bad data: open for the maximum cooldown."""
        self.failures += 1
        self._open(self.max_cooldown)

    def _open(self, seconds: float) -> None:
        self._state = BreakerState.OPEN
        self._open_until = self._clock.mono() + seconds
        self._probe_in_flight = False

    # ------------------------------------------------------------ undo (network gate)
    def snapshot(self) -> BreakerSnapshot:
        return BreakerSnapshot(
            self._state, self.failures, self.cooldown, self._open_until, self._probe_in_flight
        )

    def restore(self, snap: BreakerSnapshot) -> None:
        self._state = snap.state
        self.failures = snap.failures
        self.cooldown = snap.cooldown
        self._open_until = snap.open_until
        self._probe_in_flight = False  # the attempt being undone is over either way
