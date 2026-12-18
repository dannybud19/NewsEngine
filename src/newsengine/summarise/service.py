"""SummaryService: cache, budget, breaker, deadline and fallback around one summariser (ARCH 11).

``summarise(req)`` never raises and never waits longer than ``deadline_s`` of clock time
(``clock.wait_for``, O-38), so an alert always ships on time (D-02: availability over
latency). The order of checks follows research 07 section 7:

```
 cache hit (story_id, story_version)?            -> reuse, no call
 no primary (no key / disabled / auth failed)?   -> fallback
 breaker open (3 failures: 5 min; spend cap: until the 1st, 00:00 UTC)? -> fallback
 BudgetGuard.reserve(story_id) refuses?          -> last good result for the story, else fallback
                                                    (the slot is taken before the call starts,
                                                    settled with the real usage afterwards)
 clock.wait_for(call, deadline_s)
   ok           -> result (cached)
   late         -> fallback now; the call keeps running; late_result(req) returns it for patching
   error        -> fallback (errors listed on the result)
```

A malformed response is retried once (if the budget still allows); refusals never are.
"""

from __future__ import annotations

import asyncio
import functools
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from newsengine.clock import Clock
from newsengine.config import Settings
from newsengine.localdb import LocalDB
from newsengine.recording.recorder import Recorder
from newsengine.reliability.breaker import CircuitBreaker
from newsengine.summarise.base import (
    GuardFailure,
    SpendCapReached,
    Summariser,
    SummariserAuthError,
    SummariserBadRequest,
    SummariserError,
    SummariserRefused,
    SummariserTransient,
    SummaryRequest,
    SummaryResult,
    Usage,
)
from newsengine.summarise.budget import BudgetGuard, Reservation
from newsengine.summarise.cache import SummaryCache
from newsengine.summarise.claude import ClaudeSummariser
from newsengine.summarise.fallback import HeadlineFallbackSummariser

_log = structlog.get_logger("newsengine.summarise")
Key = tuple[str, str]


def next_month_start(now: datetime) -> datetime:
    """00:00 UTC on the 1st of the month after ``now`` (when Anthropic's spend cap resets)."""
    now = now.astimezone(UTC)
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, tzinfo=UTC)


def make_breaker(clock: Clock, failures: int = 3, cooldown_s: float = 300.0) -> CircuitBreaker:
    """3 consecutive failures -> open 5 minutes, then one half-open trial call."""
    return CircuitBreaker(
        clock, fail_threshold=failures, base_cooldown=cooldown_s, max_cooldown=cooldown_s
    )


class SummaryService:
    def __init__(
        self,
        primary: Summariser | None,
        fallback: HeadlineFallbackSummariser,
        cache: SummaryCache,
        budget: BudgetGuard | None,
        breaker: CircuitBreaker,
        clock: Clock,
        deadline_s: float = 8.0,
        *,
        hard_timeout_s: float = 45.0,
        disabled_reason: str | None = None,
        recorder: Recorder | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.cache = cache
        self.budget = budget
        self.breaker = breaker
        self.clock = clock
        self.deadline_s = deadline_s
        self.hard_timeout_s = hard_timeout_s
        self.disabled_reason = disabled_reason or (None if primary is not None else "no_primary")
        self.recorder = recorder
        self.api_calls = 0
        self.unsummarised_fallbacks = 0
        self._pending: dict[Key, asyncio.Task[tuple[SummaryResult | None, tuple[str, ...]]]] = {}

    # ------------------------------------------------------------ public
    async def summarise(self, req: SummaryRequest) -> SummaryResult:
        """A reason for ``req`` within ``deadline_s``. Never raises."""
        try:
            result = await self._summarise(req)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # last line of defence: an alert must still ship
            _log.exception("summariser_internal_error", story_id=req.story_id)
            result = self.fallback.build(req, errors=(f"internal:{type(exc).__name__}",))
        if not result.is_model_output:
            self.unsummarised_fallbacks += 1
        return result

    async def late_result(self, req: SummaryRequest) -> SummaryResult | None:
        """After a deadline miss: wait for the call still running (bounded by the hard timeout)
        and return its result if it is a model result, for ``AlertComposer.patch``."""
        key = (req.story_id, req.story_version)
        task = self._pending.get(key)
        if task is not None:
            result, _ = await asyncio.shield(task)
            return result if result is not None and result.is_model_output else None
        entry = self.cache.get(*key)
        return entry.result if entry is not None and entry.result.is_model_output else None

    async def aclose(self) -> None:
        for task in list(self._pending.values()):
            task.cancel()
        await asyncio.gather(*self._pending.values(), return_exceptions=True)
        self._pending.clear()

    # ------------------------------------------------------------ flow
    async def _summarise(self, req: SummaryRequest) -> SummaryResult:
        hit = self.cache.lookup(req, self.clock.now())
        if hit is not None:
            self._record(req, hit)  # may be a new day or story version
            return hit
        if self.primary is None or self.disabled_reason is not None:
            return self._fallback(req, f"disabled:{self.disabled_reason or 'no_primary'}")

        key = (req.story_id, req.story_version)
        task = self._pending.get(key)
        if task is None:
            if not self.breaker.allow():
                return self._fallback(req, "breaker_open")
            reservation = self._reserve(req)
            if isinstance(reservation, str):
                self.breaker.release_probe()
                last = self.cache.last_good(req.story_id)
                return last if last is not None else self._fallback(req, f"budget:{reservation}")
            # reserve() and ensure_future() run with no await between them, so concurrent
            # requests cannot all pass the caps (PR #14 review, blocking item 1)
            task = asyncio.ensure_future(self._call(req, reservation))
            self._pending[key] = task
            task.add_done_callback(functools.partial(self._forget, key))

        try:
            result, errors = await self.clock.wait_for(asyncio.shield(task), self.deadline_s)
        except TimeoutError:
            return self._fallback(req, "deadline")
        if result is None:
            return self.fallback.build(req, errors=errors, now=self.clock.now())
        return result

    def _forget(self, key: Key, task: asyncio.Future[Any]) -> None:
        if self._pending.get(key) is task:
            del self._pending[key]

    def _fallback(self, req: SummaryRequest, error: str) -> SummaryResult:
        return self.fallback.build(req, errors=(error,), now=self.clock.now())

    def _reserve(self, req: SummaryRequest) -> Reservation | str | None:
        """A budget slot for one call (``None`` when there is no budget guard)."""
        return None if self.budget is None else self.budget.reserve(req.story_id)

    async def _call(
        self, req: SummaryRequest, reservation: Reservation | None
    ) -> tuple[SummaryResult | None, tuple[str, ...]]:
        assert self.primary is not None
        errors: list[str] = []
        # Every exit below resolves a claimed half-open probe: success -> record_success,
        # failure -> _on_failure, cancellation -> release_probe (PR #14 re-review).
        for attempt in (1, 2):
            self.api_calls += 1
            try:
                res = await self.clock.wait_for(self.primary.summarise(req), self.hard_timeout_s)
            except TimeoutError:
                err: SummariserError = SummariserTransient("hard_timeout")
            except SummariserError as exc:
                err = exc
            except asyncio.CancelledError:
                self._settle(reservation, None)
                self.breaker.release_probe()
                raise
            except Exception as exc:
                err = SummariserTransient(f"{type(exc).__name__}: {exc}")
            else:
                self._settle(
                    reservation,
                    Usage(
                        input_tokens=res.input_tokens,
                        output_tokens=res.output_tokens,
                        cost_usd=res.cost_usd,
                    ),
                )
                self.breaker.record_success()
                res = res.model_copy(
                    update={"created_at": self.clock.now(), "errors": (*errors, *res.errors)}
                )
                self.cache.put(req.story_id, req.story_version, res, self.clock.now())
                # Record here so late model replies are available for replay too.
                self._record(req, res)
                return res, ()
            self._settle(reservation, err.usage)
            errors.append(f"{err.code}:{err.detail}")
            retry = isinstance(err, GuardFailure) and err.reason == "malformed" and attempt == 1
            if retry:
                retry_slot = self._reserve(req)
                if isinstance(retry_slot, str):
                    errors.append(f"budget:{retry_slot}")
                    retry = False
                else:
                    reservation = retry_slot
            if not retry:
                self._on_failure(err, req)
                return None, tuple(errors)
        return None, tuple(errors)  # pragma: no cover (loop always returns)

    def _record(self, req: SummaryRequest, result: SummaryResult) -> None:
        if self.recorder is None or not result.is_model_output:
            return
        try:
            self.recorder.append(
                req.as_of,
                {
                    "story_id": req.story_id,
                    "story_version": req.story_version,
                    "result": result.model_dump(mode="json", exclude={"errors"}),
                },
            )
        except OSError as exc:
            _log.warning("summary_recording_failed", error=type(exc).__name__)

    def _settle(self, reservation: Reservation | None, usage: Usage | None) -> None:
        if self.budget is not None and reservation is not None:
            self.budget.settle(reservation, usage)

    def _on_failure(self, err: SummariserError, req: SummaryRequest) -> None:
        log = _log.bind(story_id=req.story_id, error=err.code, detail=err.detail)
        if isinstance(err, SpendCapReached):
            until = next_month_start(self.clock.now())
            self.breaker.trip(retry_after=(until - self.clock.now()).total_seconds())
            log.error("summariser_spend_cap_reached", open_until=until.isoformat())
        elif isinstance(err, SummariserAuthError):
            self.disabled_reason = "auth"
            self.breaker.release_probe()
            log.error("summariser_disabled_until_restart")
        elif isinstance(err, SummariserTransient):
            self.breaker.record_failure()
            log.warning("summariser_transient_failure")
        elif isinstance(err, SummariserBadRequest):
            self.breaker.release_probe()
            log.error("summariser_bad_request")
        elif isinstance(err, GuardFailure | SummariserRefused):
            self.breaker.record_success()  # the API answered; the answer was unusable
            log.warning("summariser_rejected_output")
        else:  # pragma: no cover (every SummariserError subclass is handled above)
            self.breaker.record_failure()


def build_summary_service(
    settings: Settings,
    clock: Clock,
    localdb: LocalDB,
    *,
    client: object | None = None,
    record: bool = False,
    summariser: Summariser | None = None,
) -> SummaryService:
    """Wire the live stack. No key (or ``summariser.enabled=false``) means fallback only, one
    log line, and no client is ever constructed (D-02: never crash for a missing key)."""
    cfg = settings.summariser
    key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else None
    primary: Summariser | None = summariser
    disabled: str | None = None
    if primary is None:
        if not cfg.enabled:
            disabled = "config"
            _log.info("summariser_disabled", reason="summariser.enabled=false")
        elif key is None and client is None:
            disabled = "no_api_key"
            _log.warning("summariser_disabled", reason="ANTHROPIC_API_KEY not set")
        else:
            primary = ClaudeSummariser(cfg, client, api_key=key, clock=clock)
    return SummaryService(
        primary=primary,
        recorder=Recorder.from_settings(settings, clock, "summaries") if record else None,
        fallback=HeadlineFallbackSummariser(max_words=cfg.max_words, clock=clock),
        cache=SummaryCache(localdb, resummarise_after=timedelta(minutes=cfg.resummarise_after_min)),
        budget=BudgetGuard(localdb, clock, cfg),
        breaker=make_breaker(clock, cfg.breaker_failures, cfg.breaker_cooldown_s),
        clock=clock,
        deadline_s=cfg.pipeline_deadline_s,
        hard_timeout_s=cfg.hard_timeout_s,
        disabled_reason=disabled,
    )
