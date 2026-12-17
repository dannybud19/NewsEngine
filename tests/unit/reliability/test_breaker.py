"""CircuitBreaker on the FakeClock (ARCH 6) [O-08, O-26]."""

from __future__ import annotations

from newsengine.clock import FakeClock
from newsengine.models import BreakerState
from newsengine.reliability.breaker import CircuitBreaker


def test_opens_after_five_failures_and_half_opens(fake_clock: FakeClock) -> None:
    b = CircuitBreaker(fake_clock)
    for _ in range(4):
        b.record_failure()
        assert b.state is BreakerState.CLOSED and b.allow()
    b.record_failure()
    assert b.state is BreakerState.OPEN and not b.allow()
    fake_clock.advance(29.9)
    assert not b.allow()
    fake_clock.advance(0.1)
    assert b.state is BreakerState.HALF_OPEN
    assert b.allow() is True  # the one probe
    assert b.allow() is False  # nobody else while it is in flight
    b.record_failure()
    assert b.state is BreakerState.OPEN and b.cooldown == 60
    fake_clock.advance(59)
    assert not b.allow()
    fake_clock.advance(1)
    assert b.allow()
    b.record_success()
    assert b.state is BreakerState.CLOSED and b.failures == 0 and b.cooldown == 30


def test_cooldown_caps_at_max(fake_clock: FakeClock) -> None:
    b = CircuitBreaker(fake_clock, fail_threshold=1, base_cooldown=30, max_cooldown=100)
    b.record_failure()
    for expected in (60, 100, 100):
        fake_clock.advance(b.open_for)
        assert b.allow()
        b.record_failure()
        assert b.cooldown == expected


def test_429_trips_with_retry_after(fake_clock: FakeClock) -> None:
    b = CircuitBreaker(fake_clock)
    b.trip(120)
    assert b.state is BreakerState.OPEN
    fake_clock.advance(119)
    assert not b.allow() and b.open_for == 1
    fake_clock.advance(1)
    assert b.allow()


def test_trip_without_retry_after_and_trip_long(fake_clock: FakeClock) -> None:
    b = CircuitBreaker(fake_clock)
    b.trip()
    assert b.open_for == 30
    b2 = CircuitBreaker(fake_clock)
    b2.trip_long()
    assert b2.open_for == 900
    fake_clock.advance(30)
    assert b.allow()
    b.trip()  # tripping while probing doubles the cooldown
    assert b.open_for == 60


def test_snapshot_restore_undoes_failure(fake_clock: FakeClock) -> None:
    b = CircuitBreaker(fake_clock, fail_threshold=1)
    snap = b.snapshot()
    b.record_failure()
    assert b.state is BreakerState.OPEN
    b.restore(snap)
    assert b.state is BreakerState.CLOSED and b.failures == 0 and b.allow()
