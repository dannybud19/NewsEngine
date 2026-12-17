"""ScriptedProvider: a provider that plays back a script of steps (BUILD_PLAN P2).

Steps: ``ok(data)`` returns data, ``fail(exc)`` raises it, ``stale(data)`` raises
``StaleData(data=data)``, ``delay(s, then)`` sleeps ``s`` seconds on the Clock first. The last
step repeats once the script runs out. With a :class:`FakeNetwork` attached, every call while
the network is down raises a connect error instead, whatever the script says.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from newsengine.clock import Clock, sleep_until
from newsengine.reliability.errors import StaleData, TransientError


@dataclass(frozen=True)
class Step:
    kind: str  # "ok" | "raise" | "stale" | "delay"
    data: Any = None
    exc: Exception | None = None
    seconds: float = 0.0
    then: Step | None = None


def ok(data: Any = None) -> Step:
    return Step("ok", data=data)


def fail(exc: Exception) -> Step:
    return Step("raise", exc=exc)


def stale(data: Any = None) -> Step:
    return Step("stale", data=data)


def delay(seconds: float, then: Step | None = None) -> Step:
    return Step("delay", seconds=seconds, then=then or ok())


def connect_error() -> TransientError:
    return TransientError("connect failed (scripted)", is_connect=True)


@dataclass
class FakeNetwork:
    up: bool = True


@dataclass
class ScriptedProvider:
    name: str
    steps: list[Step] = field(default_factory=lambda: [ok()])
    capabilities: frozenset[Hashable] = frozenset({"quote"})
    clock: Clock | None = None
    network: FakeNetwork | None = None
    calls: int = 0

    @classmethod
    def of(
        cls,
        name: str,
        *steps: Step,
        caps: Iterable[Hashable] = ("quote",),
        clock: Clock | None = None,
        network: FakeNetwork | None = None,
    ) -> ScriptedProvider:
        return cls(name, list(steps) or [ok()], frozenset(caps), clock=clock, network=network)

    async def fetch(self) -> Any:
        self.calls += 1
        if self.network is not None and not self.network.up:
            raise connect_error()
        idx = min(self.calls - 1, len(self.steps) - 1)
        return await self._play(self.steps[idx])

    async def _play(self, step: Step) -> Any:
        if step.kind == "ok":
            return step.data if step.data is not None else f"{self.name}-data"
        if step.kind == "raise":
            assert step.exc is not None
            raise step.exc
        if step.kind == "stale":
            raise StaleData(f"{self.name} stale", data=step.data, provider=self.name)
        if step.kind == "delay":
            assert self.clock is not None, "delay() needs a clock"
            await sleep_until(self.clock, self.clock.now() + timedelta(seconds=step.seconds))
            assert step.then is not None
            return await self._play(step.then)
        raise AssertionError(step.kind)

    async def aclose(self) -> None:
        return None


async def fetch(p: ScriptedProvider) -> Any:
    """The ``op`` every chain test passes: ``chain.call(fetch, "quote")``."""
    return await p.fetch()
