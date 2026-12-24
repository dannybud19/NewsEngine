"""Ordered failover chain with breakers, limits, quotas, stale failover and sticky fallback
(ARCH 6) [D-02, D-05, O-08 as revised by O-26, O-43].

``call(op, need)`` walks the providers in config order and returns the first good answer with
the provider's name. A provider is skipped when it lacks the capability, its breaker is open,
its daily quota is down to the reserve, or its limiter has no capacity. Each attempt runs
under the retry policy and a Clock-driven timeout. Outcomes:

- ok                  -> breaker success; return
- StaleData           -> try the next provider; breaker untouched [O-26]
- RateLimited         -> breaker.trip(retry_after); next
- AuthError, BadData  -> breaker opens for the long cooldown; next
- TransientError      -> breaker.record_failure() (after retries); next. Connect errors are
                         reported to the network gate with an undo, so an "everything is
                         offline" cycle leaves the breakers as they were [O-43]

Sticky fallback: after failing over to a lower provider, stay on it for ``sticky_s`` (5 min)
before trying the higher ones first again. Stickiness is kept per capability (``need``), so
a bars failover never moves quote calls off a healthy primary. That is the only hysteresis
kept (no weighted health scores, O-26).

Providers only need ``name`` and ``capabilities``; ``need`` is any hashable capability value
(P3 adds the ``Capability`` enum in ``providers/base.py``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Hashable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import datetime, timedelta
from typing import Any, Protocol

from newsengine.clock import Clock
from newsengine.logging import get_logger
from newsengine.models import BreakerState, ProviderStatus
from newsengine.reliability.breaker import CircuitBreaker
from newsengine.reliability.errors import (
    AllProvidersFailed,
    AuthError,
    BadData,
    BreakerOpen,
    Offline,
    ProviderError,
    QuotaExhausted,
    RateLimited,
    StaleData,
    TransientError,
    classify_http,
    error_text,
)
from newsengine.reliability.limiter import ProviderLimiter, QuotaCounter
from newsengine.reliability.netgate import NetworkGate
from newsengine.reliability.retry import RetryConfig, retry_policy

log = get_logger(__name__)


class ChainProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def capabilities(self) -> Collection[Hashable]: ...


class _Skipped(ProviderError):
    """Recorded in AllProvidersFailed.errors for providers that were not attempted."""


class LacksCapability(_Skipped):
    pass


class LimiterFull(_Skipped):
    pass


class FailoverChain[P: ChainProvider]:
    def __init__(
        self,
        providers: Sequence[P],
        *,
        clock: Clock,
        breakers: Mapping[str, CircuitBreaker] | None = None,
        limiters: Mapping[str, ProviderLimiter] | None = None,
        quotas: Mapping[str, QuotaCounter] | None = None,
        netgate: NetworkGate | None = None,
        sticky_s: float = 300.0,
        retry: RetryConfig | None = None,
        attempt_timeout_s: float = 15.0,
        kind: str = "price",
    ) -> None:
        names = [p.name for p in providers]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate provider names in chain: {names}")
        self.providers = list(providers)
        self.kind = kind
        self._clock = clock
        self.breakers: dict[str, CircuitBreaker] = {
            n: (breakers or {}).get(n) or CircuitBreaker(clock) for n in names
        }
        self.limiters = dict(limiters or {})
        self.quotas = dict(quotas or {})
        self.netgate = netgate
        self.sticky_s = sticky_s
        self.attempt_timeout_s = attempt_timeout_s
        self._retry = retry_policy(retry, clock)
        self._sticky: dict[Hashable, tuple[str, datetime]] = {}  # need -> (provider, until)
        self._active: str | None = None
        self._last_ok: dict[str, datetime] = {}
        self._last_error: dict[str, str] = {}  # why a provider is failing; gone once it answers
        self._failing: dict[str, str] = {}  # error type already logged for it
        self.last_results: list[tuple[str, Exception | None]] = []

    # ------------------------------------------------------------ ordering
    def _sticky_for(self, need: Hashable) -> str | None:
        entry = self._sticky.get(need)
        if entry is None:
            return None
        if self._clock.now() >= entry[1]:
            del self._sticky[need]
            return None
        return entry[0]

    def _ordered(self, need: Hashable, *, use_sticky: bool) -> list[P]:
        sticky = self._sticky_for(need) if use_sticky else None
        if sticky is None:
            return list(self.providers)
        idx = next(i for i, p in enumerate(self.providers) if p.name == sticky)
        # the sticky provider first, then the ones below it, then the ones above it
        return self.providers[idx:] + self.providers[:idx]

    def _skip_reason(
        self, p: P, need: Hashable, *, reserve_ok: bool = False
    ) -> ProviderError | None:
        if need not in p.capabilities:
            return LacksCapability(f"{p.name} lacks {need}")
        quota = self.quotas.get(p.name)
        if quota is not None and not quota.has_room(reserve_ok=reserve_ok):
            return QuotaExhausted(f"{p.name} quota at reserve")
        limiter = self.limiters.get(p.name)
        if limiter is not None and not limiter.has_capacity():
            return LimiterFull(f"{p.name} limiter full")
        if not self.breakers[p.name].allow():  # last: allow() may claim the half-open probe
            return BreakerOpen(f"{p.name} breaker open")
        return None

    # ------------------------------------------------------------ one attempt
    async def _attempt[T](
        self,
        p: P,
        op: Callable[[P], Awaitable[T]],
        consumed: list[int],
        reserve_ok: bool = False,
    ) -> T:
        quota = self.quotas.get(p.name)
        limiter: AbstractAsyncContextManager[Any] = self.limiters.get(p.name) or nullcontext()

        async def once() -> T:
            if quota is not None:
                if not quota.try_consume(reserve_ok=reserve_ok):
                    raise QuotaExhausted(f"{p.name} quota at reserve")
                consumed[0] += 1
            try:
                async with limiter:
                    return await self._clock.wait_for(op(p), self.attempt_timeout_s)
            except ProviderError:
                raise
            except Exception as exc:  # adapters should map errors; be safe if one did not
                raise classify_http(exc, now=self._clock.now()) from exc

        return await self._retry(once)

    async def _try[T](self, p: P, op: Callable[[P], Awaitable[T]], reserve_ok: bool = False) -> T:
        """One provider, with every outcome settled on its breaker (never left half-open)."""
        consumed = [0]
        try:
            result = await self._attempt(p, op, consumed, reserve_ok)
        except Exception as exc:
            self._on_failure(p, exc, consumed[0])
            raise
        except BaseException:  # cancelled mid-probe: no verdict, hand the probe slot back
            self.breakers[p.name].release_probe()
            raise
        return result

    def _on_failure(self, p: P, exc: Exception, consumed: int = 0) -> None:
        breaker = self.breakers[p.name]
        quota = self.quotas.get(p.name)
        undo: Callable[[], None] | None = None
        if isinstance(exc, StaleData):
            # stale is not ill health while CLOSED, but a half-open probe that comes back
            # stale has not shown recovery: re-open with backoff and retry later
            if breaker.state is BreakerState.HALF_OPEN:
                breaker.record_failure()
        elif isinstance(exc, QuotaExhausted):
            breaker.release_probe()
        elif isinstance(exc, RateLimited):
            breaker.trip(exc.retry_after)
        elif isinstance(exc, AuthError | BadData):
            breaker.trip_long()
        else:
            snap = breaker.snapshot()
            breaker.record_failure()
            if isinstance(exc, TransientError) and exc.is_connect:
                # if the gate decides this cycle was "offline", put back both the breaker
                # failure and the quota these attempts used [O-43]

                def undo() -> None:
                    breaker.restore(snap)
                    if quota is not None and consumed:
                        quota.refund(consumed)

        self._last_error[p.name] = error_text(exc)
        kind = type(exc).__name__
        if self._failing.get(p.name) != kind:  # state changes only, not every poll
            self._failing[p.name] = kind
            log.info("provider.failed", provider=p.name, error=kind, detail=str(exc))
        self._report(p.name, exc, undo)

    def _report(self, name: str, exc: Exception | None, undo: Callable[[], None] | None) -> None:
        self.last_results.append((name, exc))
        if self.netgate is not None and self.netgate.in_cycle():
            self.netgate.note(name, exc, undo)

    async def _run_cycle[T](self, body: Callable[[], Awaitable[T]]) -> T:
        """Run ``body`` inside a network-gate cycle (its own one if none is open)."""
        self.last_results = []
        if self.netgate is None:
            return await body()
        if self.netgate.blocks():
            raise Offline("network gate is offline")
        if self.netgate.in_cycle():
            return await body()
        async with self.netgate.cycle():
            return await body()

    # ------------------------------------------------------------ public API
    async def call[T](
        self, op: Callable[[P], Awaitable[T]], need: Hashable, *, reserve_ok: bool = False
    ) -> tuple[T, str]:
        """First good answer as ``(result, provider_name)``; raises :class:`Offline` or
        :class:`AllProvidersFailed`. ``reserve_ok`` lets backfill and on-demand calls use the
        10% daily quota reserve (P8a backfill)."""

        async def body() -> tuple[T, str]:
            errors: dict[str, Exception] = {}
            top = next((p.name for p in self.providers if need in p.capabilities), None)
            for p in self._ordered(need, use_sticky=True):
                skip = self._skip_reason(p, need, reserve_ok=reserve_ok)
                if skip is not None:
                    errors[p.name] = skip
                    continue
                try:
                    result = await self._try(p, op, reserve_ok)
                except Exception as exc:
                    errors[p.name] = exc
                    continue
                self._on_success(p.name, need, failed_over=p.name != top)
                return result, p.name
            raise AllProvidersFailed(errors)

        return await self._run_cycle(body)

    async def fan_in[T](
        self,
        op: Callable[[P], Awaitable[T]],
        need: Hashable,
        n: int = 2,
        *,
        exclude: Collection[str] = (),
        reserve_ok: bool = False,
    ) -> list[tuple[T, str]]:
        """Answers from the top ``n`` healthy providers, in config order (news uses this so
        outlet counts see more than one feed, D-07). Providers named in ``exclude`` are not
        asked (the price cross-check uses this to reach a second source, P3). Raises
        :class:`AllProvidersFailed` only when none answered."""

        async def body() -> list[tuple[T, str]]:
            errors: dict[str, Exception] = {}
            out: list[tuple[T, str]] = []
            for p in self._ordered(need, use_sticky=False):
                if len(out) >= n:
                    break
                if p.name in exclude:
                    continue
                skip = self._skip_reason(p, need, reserve_ok=reserve_ok)
                if skip is not None:
                    errors[p.name] = skip
                    continue
                try:
                    result = await self._try(p, op, reserve_ok)
                except Exception as exc:
                    errors[p.name] = exc
                    continue
                self._mark_ok(p.name)
                out.append((result, p.name))
            if not out:
                raise AllProvidersFailed(errors)
            return out

        return await self._run_cycle(body)

    def _mark_ok(self, name: str) -> None:
        self.breakers[name].record_success()
        self._last_ok[name] = self._clock.now()
        self._last_error.pop(name, None)
        if self._failing.pop(name, None) is not None:
            log.info("provider.recovered", provider=name)
        self._report(name, None, None)

    def _on_success(self, name: str, need: Hashable, *, failed_over: bool) -> None:
        """Stickiness is per capability: a bars failover must not move quotes [review #13]."""
        self._mark_ok(name)
        self._active = name
        if not failed_over:
            self._sticky.pop(need, None)
        elif self._sticky_for(need) != name:
            until = self._clock.now() + timedelta(seconds=self.sticky_s)
            self._sticky[need] = (name, until)
            log.info("provider.failover", need=str(need), to=name, sticky_until=until.isoformat())

    def sticky_until(self, name: str, need: Hashable | None = None) -> datetime | None:
        """When ``name`` stops being sticky for ``need`` (or, with no need, the latest across
        all capabilities); None if it is not sticky."""
        needs = [need] if need is not None else list(self._sticky)
        ends = [
            self._sticky[n][1] for n in needs if self._sticky_for(n) == name and n in self._sticky
        ]
        return max(ends) if ends else None

    def status(self) -> list[ProviderStatus]:
        out = []
        for p in self.providers:
            quota = self.quotas.get(p.name)
            breaker = self.breakers[p.name]
            out.append(
                ProviderStatus(
                    name=p.name,
                    kind=self.kind,
                    breaker=breaker.state,
                    active=p.name == self._active,
                    last_ok=self._last_ok.get(p.name),
                    consecutive_failures=breaker.failures,
                    quota_used=quota.used if quota else None,
                    quota_left=quota.left if quota else None,
                    sticky_until=self.sticky_until(p.name),
                    last_error=self._last_error.get(p.name),
                )
            )
        return out
