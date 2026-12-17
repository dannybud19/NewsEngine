"""Retry policy for provider calls, driven by the injected Clock (ARCH 6) [O-08, O-30, O-38].

``tenacity`` keeps its own time unless told otherwise, so:

- backoff sleeps go through the Clock, chunked to at most 5 s each (O-30);
- the "give up after 20 s" stop reads ``clock.mono()``, not the process monotonic clock;
- the random jitter comes from a seeded ``random.Random`` so replays are identical (P6).

Only :class:`TransientError` (timeouts, connect errors, 5xx) is retried. 429, auth and bad
data go straight back to the chain, which reacts with its breaker.
"""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tenacity import AsyncRetrying, RetryCallState, retry_if_exception_type, stop_after_attempt
from tenacity.stop import stop_base
from tenacity.wait import wait_base

from newsengine.clock import MAX_SLEEP_CHUNK_S, Clock
from newsengine.reliability.errors import TransientError


@dataclass(frozen=True)
class RetryConfig:
    attempts: int = 3
    max_elapsed_s: float = 20.0
    wait_multiplier_s: float = 0.5
    wait_max_s: float = 10.0
    seed: int = 17


_START_ATTR = "_newsengine_clock_start"


class clock_stop_after(stop_base):
    """Stop once ``seconds`` of Clock time have passed since the first attempt."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self.clock = clock
        self.seconds = seconds

    def __call__(self, retry_state: RetryCallState) -> bool:
        start = getattr(retry_state, _START_ATTR, None)
        if start is None:
            return False
        return bool(self.clock.mono() - start >= self.seconds)


class seeded_random_exponential(wait_base):
    """Full-jitter exponential backoff: uniform(0, min(max, multiplier * 2 ** attempt))."""

    def __init__(self, rng: random.Random, multiplier: float, maximum: float) -> None:
        self.rng = rng
        self.multiplier = multiplier
        self.maximum = maximum

    def __call__(self, retry_state: RetryCallState) -> float:
        upper = min(self.maximum, self.multiplier * 2**retry_state.attempt_number)
        return self.rng.uniform(0.0, upper)


def chunked_sleep(clock: Clock) -> Callable[[float], Awaitable[None]]:
    """A ``sleep`` for tenacity that never hands the Clock more than 5 s at once [O-30]."""

    async def _sleep(seconds: float) -> None:
        remaining = float(seconds)
        while remaining > 0:
            step = min(remaining, MAX_SLEEP_CHUNK_S)
            await clock.sleep(step)
            remaining -= step

    return _sleep


def retry_policy(cfg: RetryConfig | None, clock: Clock) -> AsyncRetrying:
    """``await retry_policy(cfg, clock)(fn, *args)`` retries ``fn`` on transient errors only."""
    cfg = cfg or RetryConfig()

    def _mark_start(retry_state: RetryCallState) -> None:
        if getattr(retry_state, _START_ATTR, None) is None:
            setattr(retry_state, _START_ATTR, clock.mono())

    return AsyncRetrying(
        sleep=chunked_sleep(clock),
        stop=stop_after_attempt(cfg.attempts) | clock_stop_after(clock, cfg.max_elapsed_s),
        wait=seeded_random_exponential(
            random.Random(cfg.seed), cfg.wait_multiplier_s, cfg.wait_max_s
        ),
        retry=retry_if_exception_type(TransientError),
        before=_mark_start,
        reraise=True,
    )
