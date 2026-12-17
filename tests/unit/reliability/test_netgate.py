"""Network gate: all providers failing to connect at once = offline, breakers untouched
(ARCH 6) [O-43]."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from newsengine.clock import FakeClock, sleep_until
from newsengine.models import BreakerState
from newsengine.reliability.chain import FailoverChain
from newsengine.reliability.errors import AllProvidersFailed, Offline, TransientError
from newsengine.reliability.netgate import NetworkGate
from newsengine.reliability.retry import RetryConfig
from tests.fakes.providers import (
    FakeNetwork,
    ScriptedProvider,
    connect_error,
    fail,
    fetch,
    ok,
)


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any], datetime]] = []
        self.clock: FakeClock | None = None

    def __call__(self, kind: str, payload: dict[str, Any]) -> None:
        assert self.clock is not None
        self.items.append((kind, payload, self.clock.now()))

    def kinds(self) -> list[str]:
        return [k for k, _, _ in self.items]


def _chains(
    clock: FakeClock, gate: NetworkGate, net: FakeNetwork
) -> list[FailoverChain[ScriptedProvider]]:
    def mk(names: list[str], cap: str, kind: str) -> FailoverChain[ScriptedProvider]:
        providers = [
            ScriptedProvider.of(n, ok(f"{n}-data"), caps=(cap,), network=net) for n in names
        ]
        return FailoverChain(providers, clock=clock, netgate=gate, kind=kind)

    return [
        mk(["finnhub", "alpaca", "yfinance"], "quote", "price"),
        mk(["finnhub_news", "massive_news", "yahoo_rss"], "news", "news"),
    ]


def _all_breakers(chains: list[FailoverChain[ScriptedProvider]]):  # type: ignore[no-untyped-def]
    return [b for c in chains for b in c.breakers.values()]


async def _run_cycle(gate: NetworkGate, chains: list[FailoverChain[ScriptedProvider]]) -> list:  # type: ignore[type-arg]
    out = []
    async with gate.cycle():
        for ch in chains:
            cap = "quote" if ch.kind == "price" else "news"
            try:
                out.append(await ch.call(fetch, cap))
            except (AllProvidersFailed, Offline) as exc:
                out.append(exc)
    return out


async def test_all_connect_errors_enter_offline_without_tripping_breakers(
    fake_clock: FakeClock,
) -> None:
    events = Events()
    events.clock = fake_clock
    gate = NetworkGate(fake_clock, events)
    net = FakeNetwork(up=False)
    chains = _chains(fake_clock, gate, net)
    chains[0].breakers["finnhub"].failures = 4  # one more real failure would open it
    task = asyncio.ensure_future(_run_cycle(gate, chains))
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=120))  # retry backoff
    results = task.result()
    assert all(isinstance(r, AllProvidersFailed) for r in results)
    assert gate.offline is True
    assert events.kinds() == ["offline"]
    for b in _all_breakers(chains):
        assert b.state is BreakerState.CLOSED
    assert chains[0].breakers["finnhub"].failures == 4
    assert all(b.failures == 0 for b in _all_breakers(chains)[1:])
    # while offline, chains refuse without calling providers or touching anything
    calls_before = [p.calls for c in chains for p in c.providers]
    with pytest.raises(Offline):
        await chains[0].call(fetch, "quote")
    assert [p.calls for c in chains for p in c.providers] == calls_before


async def test_thirty_minutes_offline_recovers_within_60s() -> None:
    clock = FakeClock(datetime(2026, 12, 17, 15, 0, tzinfo=UTC))  # 15:00 UK (GMT in Dec)
    events = Events()
    events.clock = clock
    net = FakeNetwork(up=True)
    probe_provider = ScriptedProvider.of("finnhub-probe", ok("pong"), network=net)
    gate = NetworkGate(clock, events, probe=probe_provider.fetch, probe_interval_s=10)
    chains = _chains(clock, gate, net)
    down_at = clock.now() + timedelta(minutes=2, seconds=30)
    up_at = down_at + timedelta(minutes=30)
    good_quotes: list[datetime] = []

    async def poller() -> None:
        while True:
            if gate.offline:
                await gate.wait_online()
            results = await _run_cycle(gate, chains)
            if isinstance(results[0], tuple):
                good_quotes.append(clock.now())
            await sleep_until(clock, clock.now() + timedelta(seconds=60))

    async def network_script() -> None:
        await sleep_until(clock, down_at)
        net.up = False
        await sleep_until(clock, up_at)
        net.up = True

    tasks = [asyncio.ensure_future(poller()), asyncio.ensure_future(network_script())]
    try:
        await clock.run_until(up_at + timedelta(minutes=5))
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert any(t < down_at for t in good_quotes)
    assert not any(down_at + timedelta(minutes=1) < t < up_at for t in good_quotes)
    first_after = min(t for t in good_quotes if t >= up_at)
    assert first_after - up_at <= timedelta(seconds=60)
    assert events.kinds() == ["offline", "online"]
    assert gate.offline is False
    for b in _all_breakers(chains):
        assert b.state is BreakerState.CLOSED and b.failures == 0


async def test_one_provider_down_is_not_offline(fake_clock: FakeClock) -> None:
    events = Events()
    events.clock = fake_clock
    gate = NetworkGate(fake_clock, events)
    a = ScriptedProvider.of("A", fail(connect_error()))
    b = ScriptedProvider.of("B", ok("b"))
    c = FailoverChain([a, b], clock=fake_clock, netgate=gate, retry=RetryConfig(attempts=1))
    assert await c.call(fetch, "quote") == ("b", "B")
    assert gate.offline is False and events.kinds() == []
    assert c.breakers["A"].failures == 1  # the normal breaker path


async def test_non_connect_failures_are_not_offline(fake_clock: FakeClock) -> None:
    gate = NetworkGate(fake_clock)
    a = ScriptedProvider.of("A", fail(TransientError("HTTP 503")))
    c = FailoverChain([a], clock=fake_clock, netgate=gate, retry=RetryConfig(attempts=1))
    with pytest.raises(AllProvidersFailed):
        await c.call(fetch, "quote")
    assert gate.offline is False and c.breakers["A"].failures == 1


async def test_observe_cycle_rules(fake_clock: FakeClock) -> None:
    events = Events()
    events.clock = fake_clock
    gate = NetworkGate(fake_clock, events)
    assert gate.observe_cycle([]) is False and not gate.offline
    assert gate.observe_cycle([("a", connect_error()), ("b", connect_error())]) is True
    assert gate.offline
    assert gate.observe_cycle([("a", connect_error())]) is True  # still offline, no new event
    assert gate.observe_cycle([("a", connect_error()), ("b", None)]) is False
    assert not gate.offline
    assert events.kinds() == ["offline", "online"]
    with pytest.raises(RuntimeError):
        gate.note("a", None, None)


async def test_wait_online_without_probe_lets_one_trial_cycle_through(
    fake_clock: FakeClock,
) -> None:
    gate = NetworkGate(fake_clock, probe=None, probe_interval_s=10)
    gate.observe_cycle([("a", connect_error()), ("b", connect_error())])
    assert gate.blocks()
    task = asyncio.ensure_future(gate.wait_online())
    await fake_clock.run_until(fake_clock.now() + timedelta(seconds=10))
    assert task.done() and gate.offline and not gate.blocks()
    a = ScriptedProvider.of("A", ok("a"))
    c = FailoverChain([a], clock=fake_clock, netgate=gate)
    assert await c.call(fetch, "quote") == ("a", "A")
    assert gate.offline is False


async def test_probe_exception_counts_as_offline(fake_clock: FakeClock) -> None:
    async def bad_probe() -> object:
        raise TransientError("still down", is_connect=True)

    gate = NetworkGate(fake_clock, probe=bad_probe)
    assert await gate.probe_once() is False
    await gate.wait_online()  # not offline: returns at once


def test_probe_interval_comes_from_config(clean_env) -> None:  # type: ignore[no-untyped-def]
    from newsengine.config import Settings

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.network.offline_probe_interval_s == 10.0
    clock = FakeClock(datetime(2026, 12, 17, 15, 0, tzinfo=UTC))
    gate = NetworkGate(clock, probe_interval_s=settings.network.offline_probe_interval_s)
    assert gate.probe_interval_s == 10.0


async def test_one_blocked_host_for_six_cycles_trips_breaker_not_gate(
    fake_clock: FakeClock,
) -> None:
    """A firewall blocks one API host while the rest of the network works [review #13]."""
    events = Events()
    events.clock = fake_clock
    gate = NetworkGate(fake_clock, events)
    a = ScriptedProvider.of("A", fail(connect_error()))
    c = FailoverChain([a], clock=fake_clock, netgate=gate, retry=RetryConfig(attempts=1))
    for _ in range(6):
        async with gate.cycle():
            with pytest.raises(AllProvidersFailed):
                await c.call(fetch, "quote")
        assert gate.offline is False
        fake_clock.advance(10)
    assert events.kinds() == []  # no flapping
    assert c.breakers["A"].state is BreakerState.OPEN  # opened after 5 failures
    assert a.calls == 5  # the 6th cycle skipped the open breaker


def test_providers_on_one_host_count_once(fake_clock: FakeClock) -> None:
    gate = NetworkGate(fake_clock, hosts={"finnhub": "finnhub.io", "finnhub_news": "finnhub.io"})
    cycle = [("finnhub", connect_error()), ("finnhub_news", connect_error())]
    assert gate.observe_cycle(cycle) is False and not gate.offline
    assert gate.observe_cycle([*cycle, ("alpaca", connect_error())]) is True and gate.offline
    with pytest.raises(ValueError):
        NetworkGate(fake_clock, min_hosts=0)
