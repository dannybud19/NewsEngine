"""FailoverChain: order, breakers, stale failover, sticky fallback, quotas, fan-in
(ARCH 6) [D-02, D-05, O-26]."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from structlog.testing import capture_logs

from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.models import BreakerState
from newsengine.reliability.breaker import CircuitBreaker
from newsengine.reliability.chain import FailoverChain, LacksCapability
from newsengine.reliability.errors import (
    AllProvidersFailed,
    AuthError,
    BadData,
    QuotaExhausted,
    RateLimited,
    StaleData,
    TransientError,
)
from newsengine.reliability.limiter import ProviderLimiter, QuotaCounter
from newsengine.reliability.retry import RetryConfig
from tests.fakes.providers import ScriptedProvider, delay, fail, fetch, ok, stale

FAST_RETRY = RetryConfig(attempts=1)


def chain(clock: FakeClock, *providers: ScriptedProvider, **kw) -> FailoverChain[ScriptedProvider]:  # type: ignore[no-untyped-def]
    kw.setdefault("retry", FAST_RETRY)
    return FailoverChain(list(providers), clock=clock, **kw)


async def test_primary_429_fails_over_in_one_call(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", fail(RateLimited(30)), ok("a"))
    b = ScriptedProvider.of("B", ok("b"))
    c = chain(fake_clock, a, b)
    assert await c.call(fetch, "quote") == ("b", "B")
    assert c.breakers["A"].state is BreakerState.OPEN
    assert c.breakers["A"].open_for == 30
    assert a.calls == 1  # 429 is not retried


async def test_stale_data_triggers_failover(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", stale({"c": 1}))
    b = ScriptedProvider.of("B", ok("b"))
    c = chain(fake_clock, a, b)
    assert await c.call(fetch, "quote") == ("b", "B")
    assert c.breakers["A"].state is BreakerState.CLOSED  # stale is not ill health
    assert c.breakers["A"].failures == 0


async def test_all_stale_keeps_the_stale_answers(fake_clock: FakeClock) -> None:
    c = chain(fake_clock, ScriptedProvider.of("A", stale("old-a")), ScriptedProvider.of("B"))
    c.providers[1].steps = [stale("old-b")]
    with pytest.raises(AllProvidersFailed) as info:
        await c.call(fetch, "quote")
    assert info.value.stale_data() == [("A", "old-a"), ("B", "old-b")]


async def test_sticky_fallback_5_minutes(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", fail(RateLimited(30)), ok("a"))
    b = ScriptedProvider.of("B", ok("b"))
    c = chain(fake_clock, a, b)
    assert (await c.call(fetch, "quote"))[1] == "B"
    sticky = next(s for s in c.status() if s.name == "B")
    assert sticky.active and sticky.sticky_until == fake_clock.now() + timedelta(seconds=300)
    for _ in range(4):  # A is healthy again after 30 s, but we stay on B
        fake_clock.advance(60)
        assert (await c.call(fetch, "quote"))[1] == "B"
    assert a.calls == 1
    fake_clock.advance(59)  # t = 299 s
    assert (await c.call(fetch, "quote"))[1] == "B"
    fake_clock.advance(1)  # t = 300 s
    assert await c.call(fetch, "quote") == ("a", "A")
    assert all(s.sticky_until is None for s in c.status())


async def test_sticky_provider_failing_falls_back_down_then_up(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", fail(RateLimited(1)), ok("a"))
    b = ScriptedProvider.of("B", ok("b"), fail(TransientError("5xx")))
    cc = ScriptedProvider.of("C", ok("c"))
    c = chain(fake_clock, a, b, cc)
    assert (await c.call(fetch, "quote"))[1] == "B"
    fake_clock.advance(10)
    # B (sticky) fails -> C next (below B), then A would be tried after
    assert (await c.call(fetch, "quote"))[1] == "C"


async def test_skips_provider_without_capability(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", caps=("news",))
    b = ScriptedProvider.of("B", ok("b"), caps=("quote", "bars"))
    c = chain(fake_clock, a, b)
    assert await c.call(fetch, "bars") == ("b", "B")
    assert a.calls == 0
    # B is the top provider for "bars", so this is not a failover: no sticky
    assert all(s.sticky_until is None for s in c.status())
    with pytest.raises(AllProvidersFailed) as info:
        await c.call(fetch, "filings")
    assert all(isinstance(e, LacksCapability) for e in info.value.errors.values())


async def test_all_failed_raises_all_providers_failed(fake_clock: FakeClock) -> None:
    c = chain(
        fake_clock,
        ScriptedProvider.of("A", fail(TransientError("500"))),
        ScriptedProvider.of("B", fail(AuthError("401"))),
        ScriptedProvider.of("C", fail(BadData("junk"))),
    )
    with pytest.raises(AllProvidersFailed) as info:
        await c.call(fetch, "quote")
    assert list(info.value.errors) == ["A", "B", "C"]
    assert c.breakers["A"].failures == 1 and c.breakers["A"].state is BreakerState.CLOSED
    assert c.breakers["B"].open_for == 900 and c.breakers["C"].open_for == 900


async def test_fan_in_returns_top_two_healthy(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", fail(TransientError("down")))
    b = ScriptedProvider.of("B", ok("b"))
    cc = ScriptedProvider.of("C", ok("c"))
    d = ScriptedProvider.of("D", ok("d"))
    c = chain(fake_clock, a, b, cc, d, kind="news")
    assert await c.fan_in(fetch, "quote", n=2) == [("b", "B"), ("c", "C")]
    assert d.calls == 0
    assert {s.kind for s in c.status()} == {"news"}


async def test_fan_in_partial_and_none(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", ok("a"))
    b = ScriptedProvider.of("B", fail(TransientError("down")))
    c = chain(fake_clock, a, b)
    assert await c.fan_in(fetch, "quote", n=2) == [("a", "A")]
    a.steps = [fail(TransientError("down"))]
    with pytest.raises(AllProvidersFailed):
        await c.fan_in(fetch, "quote", n=2)


async def test_quota_exhausted_skips_provider(fake_clock: FakeClock) -> None:
    db = LocalDB(":memory:")
    qa = QuotaCounter(db, "A", 10, clock=fake_clock)
    assert qa.try_consume(9)  # at the 10% reserve
    a = ScriptedProvider.of("A", ok("a"))
    b = ScriptedProvider.of("B", ok("b"))
    qb = QuotaCounter(db, "B", 100, clock=fake_clock)
    c = chain(fake_clock, a, b, quotas={"A": qa, "B": qb})
    result = await c.call(fetch, "quote")
    assert result == ("b", "B") and a.calls == 0
    assert qb.used == 1
    status = {s.name: s for s in c.status()}
    assert status["A"].quota_used == 9 and status["A"].quota_left == 1
    with pytest.raises(AllProvidersFailed) as info:
        await chain(fake_clock, a, quotas={"A": qa}).call(fetch, "quote")
    assert isinstance(info.value.errors["A"], QuotaExhausted)
    db.close()


async def test_open_breaker_skipped_and_half_open_probe(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", ok("a"))
    b = ScriptedProvider.of("B", ok("b"))
    br = CircuitBreaker(fake_clock)
    br.trip(60)
    c = chain(fake_clock, a, b, breakers={"A": br}, sticky_s=0)
    assert (await c.call(fetch, "quote"))[1] == "B"
    fake_clock.advance(60)
    assert (await c.call(fetch, "quote"))[1] == "A"
    assert br.state is BreakerState.CLOSED


async def test_attempt_timeout_uses_clock(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", delay(30, ok("late")), clock=fake_clock)
    b = ScriptedProvider.of("B", ok("b"))
    c = chain(fake_clock, a, b, attempt_timeout_s=15)
    task = asyncio.ensure_future(c.call(fetch, "quote"))
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=16))
    assert task.result() == ("b", "B")
    assert c.breakers["A"].failures == 1


async def test_unmapped_exception_is_classified(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", fail(ValueError("bad json")))
    c = chain(fake_clock, a, ScriptedProvider.of("B"))
    await c.call(fetch, "quote")
    assert c.breakers["A"].open_for == 900  # ValueError -> BadData -> long open


async def test_limiter_used_and_duplicate_names_rejected(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", ok("a"))
    c = chain(fake_clock, a, limiters={"A": ProviderLimiter(1, 60, fake_clock)})
    assert await c.call(fetch, "quote") == ("a", "A")
    with pytest.raises(ValueError):
        chain(fake_clock, a, ScriptedProvider.of("A"))


async def test_stale_error_carries_data() -> None:
    err = StaleData("old", data=1)
    assert err.data == 1


# ---------------------------------------------------------------- review #13 fixes


async def test_half_open_probe_returning_stale_reopens_and_retries_later(
    fake_clock: FakeClock,
) -> None:
    a = ScriptedProvider.of("A", fail(RateLimited(30)), stale("old"), ok("a"))
    b = ScriptedProvider.of("B", ok("b"))
    c = chain(fake_clock, a, b, sticky_s=0)
    assert (await c.call(fetch, "quote"))[1] == "B"  # A 429 -> open 30 s
    fake_clock.advance(30)
    assert (await c.call(fetch, "quote"))[1] == "B"  # A probe comes back stale
    assert c.breakers["A"].state is BreakerState.OPEN  # re-opened with backoff, not stuck
    assert c.breakers["A"].open_for == 60
    fake_clock.advance(60)
    assert await c.call(fetch, "quote") == ("a", "A")  # retried later and recovered
    assert c.breakers["A"].state is BreakerState.CLOSED and a.calls == 3


async def test_stale_while_closed_does_not_count_as_failure(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", stale("old"))
    c = chain(fake_clock, a, ScriptedProvider.of("B"))
    for _ in range(10):
        await c.call(fetch, "quote")
    assert c.breakers["A"].state is BreakerState.CLOSED and c.breakers["A"].failures == 0


async def test_half_open_probe_hitting_quota_releases_the_slot(fake_clock: FakeClock) -> None:
    db = LocalDB(":memory:")
    qa = QuotaCounter(db, "A", 100, clock=fake_clock)
    a = ScriptedProvider.of("A", ok("a"))
    br = CircuitBreaker(fake_clock)
    br.trip(30)
    fake_clock.advance(30)
    assert br.allow()  # someone else claimed the probe and then hit the quota mid-call
    c = chain(fake_clock, a, ScriptedProvider.of("B"), breakers={"A": br}, quotas={"A": qa})
    c._on_failure(a, QuotaExhausted("A quota at reserve"))
    assert br.state is BreakerState.HALF_OPEN and br.allow()  # slot handed back
    br.release_probe()
    assert await c.call(fetch, "quote") == ("a", "A")
    db.close()


async def test_cancelled_probe_releases_the_slot(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", delay(100, ok("late")), ok("a"), clock=fake_clock)
    br = CircuitBreaker(fake_clock)
    br.trip(30)
    fake_clock.advance(30)
    c = chain(fake_clock, a, breakers={"A": br}, attempt_timeout_s=1000)
    task = asyncio.ensure_future(c.call(fetch, "quote"))
    await fake_clock.settle()
    assert a.calls == 1 and br.state is BreakerState.HALF_OPEN
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert br.state is BreakerState.HALF_OPEN
    assert await c.call(fetch, "quote") == ("a", "A")  # not stuck
    assert br.state is BreakerState.CLOSED


async def test_sticky_is_per_capability(fake_clock: FakeClock) -> None:
    finnhub = ScriptedProvider.of("finnhub", ok("fq"), caps=("quote",))
    alpaca = ScriptedProvider.of("alpaca", ok("aq"), caps=("quote", "bars"))
    yfinance = ScriptedProvider.of("yfinance", ok("yb"), caps=("quote", "bars"))
    c = chain(fake_clock, finnhub, alpaca, yfinance)
    alpaca.steps = [fail(TransientError("bars 503"))]
    assert await c.call(fetch, "bars") == ("yb", "yfinance")  # bars failover -> sticky (bars)
    for _ in range(3):
        assert (await c.call(fetch, "quote"))[1] == "finnhub"  # quotes unaffected
    assert c.sticky_until("yfinance", "bars") == fake_clock.now() + timedelta(seconds=300)
    assert c.sticky_until("yfinance", "quote") is None
    alpaca.steps = [ok("ab")]
    assert (await c.call(fetch, "bars"))[1] == "yfinance"  # still sticky for bars


async def test_offline_cycle_refunds_quota(fake_clock: FakeClock) -> None:
    from newsengine.reliability.netgate import NetworkGate
    from tests.fakes.providers import connect_error

    db = LocalDB(":memory:")
    quotas = {n: QuotaCounter(db, n, 1000, clock=fake_clock) for n in ("A", "B")}
    gate = NetworkGate(fake_clock)
    a = ScriptedProvider.of("A", fail(connect_error()))
    b = ScriptedProvider.of("B", fail(connect_error()))
    c = FailoverChain([a, b], clock=fake_clock, netgate=gate, quotas=quotas)  # 3 attempts each
    task = asyncio.ensure_future(c.call(fetch, "quote"))
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=120))
    assert isinstance(task.exception(), AllProvidersFailed)
    assert gate.offline and a.calls == 3 and b.calls == 3
    assert quotas["A"].used == 0 and quotas["B"].used == 0  # refunded
    # a cycle that is not "offline" keeps its quota use
    gate2 = NetworkGate(fake_clock)
    ok_b = ScriptedProvider.of("B", ok("b"))
    c2 = FailoverChain([a, ok_b], clock=fake_clock, netgate=gate2, quotas=quotas, retry=FAST_RETRY)
    await c2.call(fetch, "quote")
    assert quotas["A"].used == 1 and quotas["B"].used == 1
    db.close()


async def test_fan_in_exclude_skips_named_providers(fake_clock: FakeClock) -> None:
    a, b, c = (ScriptedProvider.of(n, ok(n.lower())) for n in "ABC")
    ch = chain(fake_clock, a, b, c)
    assert await ch.fan_in(fetch, "quote", n=1, exclude={"A"}) == [("b", "B")]
    assert a.calls == 0


async def test_last_error_says_why_and_never_shows_a_url(fake_clock: FakeClock) -> None:
    """B8: a rejected key is visible in the status, and gone once the provider answers."""
    boom = TransientError("connect failed: https://x.test/quote?token=abc123 refused")
    a = ScriptedProvider.of("A", fail(AuthError("HTTP 401")), fail(boom), ok("a"))
    c = chain(fake_clock, a)
    assert c.status()[0].last_error is None
    with pytest.raises(AllProvidersFailed):
        await c.call(fetch, "quote")
    assert c.status()[0].last_error == "AuthError: HTTP 401"
    with pytest.raises(AllProvidersFailed):  # skipped (breaker open): the reason stays
        await c.call(fetch, "quote")
    assert c.status()[0].last_error == "AuthError: HTTP 401"
    fake_clock.advance(900)
    with pytest.raises(AllProvidersFailed):
        await c.call(fetch, "quote")
    assert c.status()[0].last_error == "TransientError: connect failed: <url> refused"
    fake_clock.advance(1800)
    await c.call(fetch, "quote")
    assert c.status()[0].last_error is None


async def test_repeated_failure_is_logged_once(fake_clock: FakeClock) -> None:
    a = ScriptedProvider.of("A", *[fail(TransientError("HTTP 503"))] * 4, ok("a"))
    b = ScriptedProvider.of("B", ok("b"))
    c = chain(fake_clock, a, b, sticky_s=0)
    with capture_logs() as logs:
        for _ in range(5):
            await c.call(fetch, "quote")
    about_a = [e["event"] for e in logs if e.get("provider") == "A"]
    assert about_a == ["provider.failed", "provider.recovered"]
