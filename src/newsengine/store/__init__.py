"""Persistence: the Store protocol and its implementations (ARCH 14)."""

from newsengine.store.base import FOREVER_FIELDS, Store
from newsengine.store.memory import InMemoryStore

__all__ = ["FOREVER_FIELDS", "InMemoryStore", "Store"]
