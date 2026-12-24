"""Choose and build the store from settings (ARCH 14.2) [D-11, D-23, O-12, O-25].

| ``storage.backend`` | ``MONGODB_URI`` | store                                              |
|---------------------|-----------------|----------------------------------------------------|
| ``auto`` (default)  | set             | ``DurableStore`` (hot + outbox) over ``MongoStore`` |
| ``auto``            | empty           | ``LocalStore`` (memory + ``state/rows.sqlite3``)   |
| ``memory``          | any             | ``InMemoryStore``                                  |
| ``mongo``           | set             | ``DurableStore`` over ``MongoStore``               |
| ``mongo``           | empty           | refuses to start (a clear message, no crash loop)  |

``store_backend`` answers one question, Mongo or not: "memory" there covers both stores that
run without it. Without a state folder (tests, replay) there is no file either [O-88].

The engine never talks to ``MongoStore`` directly: it always sits behind the outbox, so a
Mongo outage never blocks an alert (O-25).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from newsengine.clock import Clock
from newsengine.config import Settings
from newsengine.localdb import LocalDB
from newsengine.store.base import Store
from newsengine.store.durable import DurableStore
from newsengine.store.local import ROWS_FILE, LocalStore
from newsengine.store.memory import InMemoryStore
from newsengine.store.mongo import MongoStore


class StorageConfigError(ValueError):
    pass


def store_backend(settings: Settings) -> Literal["memory", "mongo"]:
    backend = settings.storage.backend
    has_uri = settings.has_secret("mongodb_uri")
    if backend == "memory":
        return "memory"
    if backend == "mongo" and not has_uri:
        raise StorageConfigError(
            "storage.backend is 'mongo' but MONGODB_URI is empty: set it in .env, or use "
            "backend 'auto' to fall back to the in-memory store"
        )
    return "mongo" if has_uri else "memory"


def make_mongo(
    settings: Settings,
    client_factory: Callable[..., Any] | None = None,
    clock: Clock | None = None,
) -> MongoStore:
    uri = settings.mongodb_uri
    if uri is None:
        raise StorageConfigError("MONGODB_URI is not set")
    kw: dict[str, Any] = {"clock": clock}
    if client_factory is not None:
        kw["client_factory"] = client_factory
    return MongoStore(uri.get_secret_value(), settings.storage.db, **kw)


def build_store(
    settings: Settings,
    clock: Clock,
    localdb: LocalDB,
    *,
    client_factory: Callable[..., Any] | None = None,
) -> Store:
    if store_backend(settings) == "memory":
        if settings.storage.backend == "memory" or localdb.path == ":memory:":
            return InMemoryStore()
        return LocalStore(Path(localdb.path).with_name(ROWS_FILE))
    return DurableStore(
        make_mongo(settings, client_factory, clock),
        InMemoryStore(),
        localdb,
        clock,
        hot_window_h=settings.storage.hot_window_h,
        tickers=list(settings.symbols),
        remote_timeout_s=settings.storage.remote_timeout_s,
        init_timeout_s=settings.storage.init_timeout_s,
    )
