"""Store contract fixtures. Every backend listed in ``BACKENDS`` runs the whole contract suite.

Later phases append backends: ``durable`` (P9, memory-backed fake Mongo) and ``mongo``
(P9, skipped unless ``MONGODB_URI`` is set).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from newsengine.store import InMemoryStore, Store

StoreFactory = Callable[[], Awaitable[Store]]


async def _memory() -> Store:
    return InMemoryStore()


BACKENDS: dict[str, StoreFactory] = {"memory": _memory}


@pytest.fixture(params=sorted(BACKENDS))
async def store(request: pytest.FixtureRequest) -> AsyncIterator[Store]:
    s = await BACKENDS[request.param]()
    await s.init()
    try:
        yield s
    finally:
        await s.close()
