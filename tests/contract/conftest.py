"""Store contract fixtures. Every backend listed here runs the whole contract suite.

| backend         | what it is                                          | runs           |
|-----------------|-----------------------------------------------------|----------------|
| ``memory``      | ``InMemoryStore``                                   | always         |
| ``mongo_fake``  | ``MongoStore`` on the fake client, numpy similar()  | always         |
| ``mongo_fake_vs`` | the same with the fake ``$vectorSearch`` index    | always         |
| ``durable``     | ``DurableStore`` (hot + SQLite outbox) over the fake | always        |
| ``mongo``       | ``MongoStore`` on a real server, fresh db per test  | if MONGODB_URI |

Danny runs the real one with ``MONGODB_URI=... pytest tests/contract -m mongo`` against
``mongodb/mongodb-atlas-local`` or Atlas (docs/MONGO.md).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime

import pytest

from newsengine.clock import FakeClock
from newsengine.localdb import LocalDB
from newsengine.store import InMemoryStore, Store
from newsengine.store.durable import DurableStore
from newsengine.store.mongo import MongoStore
from tests.fakes.fake_mongo import FakeMongo

# the contract suite's NOW (tests/contract/test_store_contract.py)
CONTRACT_NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)

StoreFactory = Callable[[], Awaitable[Store]]


async def _memory() -> Store:
    return InMemoryStore()


async def _mongo_fake() -> Store:
    return MongoStore("mongodb://fake", "newsengine", client_factory=FakeMongo())


async def _mongo_fake_vs() -> Store:
    return MongoStore("mongodb://fake", "newsengine", client_factory=FakeMongo(vector_index=True))


async def _durable() -> Store:
    remote = MongoStore("mongodb://fake", "newsengine", client_factory=FakeMongo())
    return DurableStore(remote, InMemoryStore(), LocalDB(":memory:"), FakeClock(CONTRACT_NOW))


async def _mongo_real() -> Store:
    uri = os.environ.get("MONGODB_URI")
    if not uri:
        pytest.skip("MONGODB_URI is not set (D-23: no Mongo on the build box)")
    return MongoStore(uri, f"ne_contract_{uuid.uuid4().hex[:12]}")


BACKENDS: dict[str, StoreFactory] = {
    "memory": _memory,
    "mongo_fake": _mongo_fake,
    "mongo_fake_vs": _mongo_fake_vs,
    "durable": _durable,
    "mongo": _mongo_real,
}


def _param(name: str) -> object:
    marks = [pytest.mark.mongo] if name == "mongo" else []
    return pytest.param(name, marks=marks, id=name)


@pytest.fixture(params=[_param(n) for n in sorted(BACKENDS)])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[Store]:
    s = await BACKENDS[request.param]()
    if isinstance(s, MongoStore) and request.param == "mongo":
        await s.setup()  # the `db init` step (fakes start prepared)
    await s.init()
    try:
        yield s
    finally:
        if request.param == "mongo":
            assert isinstance(s, MongoStore)
            await s.client.drop_database(s.db_name)
        await s.close()
        if isinstance(s, DurableStore):
            # every row the suite queued was accepted by MongoStore on the fake server
            dead = s.localdb.fetch_sync("SELECT op, error FROM outbox_dead")
            depth = s.outbox_depth()
            s.localdb.close()
            assert not dead and depth == 0, (dead, depth)
