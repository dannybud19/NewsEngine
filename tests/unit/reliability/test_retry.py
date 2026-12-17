"""Retry policy on the Clock (ARCH 6) [O-08, O-30, O-38]."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest

from newsengine.clock import FakeClock, sleep_until
from newsengine.reliability.errors import AuthError, RateLimited, TransientError
from newsengine.reliability.retry import RetryConfig, retry_policy


class Op:
    def __init__(self, exc: Exception | None, *, succeed_on: int | None = None) -> None:
        self.exc = exc
        self.succeed_on = succeed_on
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.succeed_on is not None and self.calls >= self.succeed_on:
            return "ok"
        assert self.exc is not None
        raise self.exc


async def _drive(clock: FakeClock, coro, horizon_s: float = 120.0):  # type: ignore[no-untyped-def]
    """Run ``coro`` to completion while letting fake time jump from sleeper to sleeper."""
    import asyncio

    task = asyncio.ensure_future(coro)
    await clock.run_until(clock.now() + timedelta(seconds=horizon_s))
    assert task.done()
    return task.result()


async def test_transient_retried_3_times_then_raised(fake_clock: FakeClock) -> None:
    op = Op(TransientError("boom"))
    with pytest.raises(TransientError):
        await _drive(fake_clock, retry_policy(None, fake_clock)(op))
    assert op.calls == 3


async def test_transient_then_success(fake_clock: FakeClock) -> None:
    op = Op(TransientError("boom"), succeed_on=2)
    assert await _drive(fake_clock, retry_policy(None, fake_clock)(op)) == "ok"
    assert op.calls == 2


@pytest.mark.parametrize("exc", [AuthError("401"), RateLimited(30)])
async def test_auth_and_429_not_retried(fake_clock: FakeClock, exc: Exception) -> None:
    op = Op(exc)
    with pytest.raises(type(exc)):
        await retry_policy(None, fake_clock)(op)
    assert op.calls == 1


async def test_retry_waits_on_fake_clock(fake_clock: FakeClock) -> None:
    real_start = time.monotonic()
    mono_start = fake_clock.mono()
    sleeps: list[float] = []
    orig_sleep = fake_clock.sleep

    async def spy(seconds: float) -> None:
        sleeps.append(seconds)
        await orig_sleep(seconds)

    fake_clock.sleep = spy  # type: ignore[method-assign]
    op = Op(TransientError("boom"))
    with pytest.raises(TransientError):
        await _drive(fake_clock, retry_policy(RetryConfig(seed=3), fake_clock)(op))
    assert sleeps, "backoff must sleep through the Clock"
    assert all(s <= 5.0 for s in sleeps)  # chunked [O-30]
    assert fake_clock.mono() - mono_start >= sum(sleeps) - 1e-9
    assert time.monotonic() - real_start < 1.0


async def test_twenty_second_stop_measured_on_fake_time(fake_clock: FakeClock) -> None:
    calls = 0

    async def slow() -> None:
        nonlocal calls
        calls += 1
        await sleep_until(fake_clock, fake_clock.now() + timedelta(seconds=15))
        raise TransientError("slow and failing")

    cfg = RetryConfig(attempts=10, max_elapsed_s=20)
    with pytest.raises(TransientError):
        await _drive(fake_clock, retry_policy(cfg, fake_clock)(slow))
    assert calls == 2  # 15 s, then 30 s+ > 20 s: stop long before 10 attempts


async def test_jitter_is_seeded(fake_clock: FakeClock) -> None:
    def waits(seed: int) -> list[float]:
        policy = retry_policy(RetryConfig(seed=seed), fake_clock)
        from tenacity import RetryCallState

        out = []
        for n in (1, 2, 3):
            rs = RetryCallState(policy, fn=None, args=(), kwargs={})
            rs.attempt_number = n
            out.append(policy.wait(rs))
        return out

    assert waits(5) == waits(5)
    assert waits(5) != waits(6)
