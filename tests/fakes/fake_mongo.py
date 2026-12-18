"""A small in-memory stand-in for PyMongo's ``AsyncMongoClient`` (BUILD_PLAN P9b, D-23).

Not mongomock: only the calls ``MongoStore`` makes, with the semantics it relies on, plus a
call log so tests can assert the exact commands, filters and pipelines that were built.

What it emulates faithfully enough for the contract suite:
- every stored document goes through a real ``bson.encode``/``decode`` round trip, so
  anything MongoDB could not store fails here too, and datetimes come back as UTC with
  millisecond precision (``tz_aware=True``);
- unique indexes (``_id`` always, plus ``unique=True`` indexes) raise ``DuplicateKeyError``;
- ``$jsonSchema`` ``required`` lists on collections created or modified with a validator
  (``validationAction="error"``): an insert or update that leaves a required field missing
  raises ``WriteError`` code 121, like the server;
- filters with equality (array membership included), dotted paths, ``$gte/$gt/$lte/$lt``,
  ``$in``, ``$ne``, ``$exists``; ``sort`` and ``limit``; updates with ``$set``, ``$unset``,
  ``$min``; ``replace_one``/``update_one``/``update_many`` (with upsert) and ``bulk_write``;
- ``$vectorSearch`` when ``vector_index`` is True: exact cosine over the filtered documents,
  scored ``(1 + cos) / 2`` like Atlas; when False, ``list_search_indexes`` answers nothing
  (or raises with ``atlas=False``, like plain ``mongod``).

``down = True`` makes every call raise ``ConnectionFailure`` (the outage test, O-25).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import bson
from bson.binary import Binary
from bson.codec_options import CodecOptions
from pymongo import ReplaceOne
from pymongo.errors import (
    CollectionInvalid,
    ConnectionFailure,
    DuplicateKeyError,
    OperationFailure,
    WriteError,
)

CODEC = CodecOptions(tz_aware=True)


def roundtrip(doc: Mapping[str, Any]) -> dict[str, Any]:
    return dict(bson.decode(bson.encode(dict(doc)), codec_options=CODEC))


def get_path(doc: Mapping[str, Any], path: str) -> Any:
    cur: Any = doc
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


_MISSING = _Missing()


def _cmp_ok(value: Any, op: str, arg: Any) -> bool:
    if value is _MISSING or value is None:
        return False
    try:
        if op == "$gte":
            return bool(value >= arg)
        if op == "$gt":
            return bool(value > arg)
        if op == "$lte":
            return bool(value <= arg)
        if op == "$lt":
            return bool(value < arg)
    except TypeError:
        return False
    raise NotImplementedError(op)


def _eq(value: Any, arg: Any) -> bool:
    if isinstance(value, list) and not isinstance(arg, list):
        return arg in value
    if value is _MISSING:
        return arg is None
    return bool(value == arg)


def matches(doc: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    for path, cond in query.items():
        value = get_path(doc, path)
        if isinstance(cond, Mapping) and cond and all(str(k).startswith("$") for k in cond):
            for op, arg in cond.items():
                if op in ("$gte", "$gt", "$lte", "$lt"):
                    if not _cmp_ok(value, op, arg):
                        return False
                elif op == "$in":
                    if not any(_eq(value, a) for a in arg):
                        return False
                elif op == "$ne":
                    if _eq(value, arg):
                        return False
                elif op == "$eq":
                    if not _eq(value, arg):
                        return False
                elif op == "$exists":
                    if (value is not _MISSING) != bool(arg):
                        return False
                else:
                    raise NotImplementedError(op)
        elif not _eq(value, cond):
            return False
    return True


def _sort_key(value: Any) -> tuple[int, Any]:
    if value is _MISSING or value is None:
        return (0, 0)
    return (1, value)


def sort_docs(docs: list[dict[str, Any]], spec: Sequence[tuple[str, int]] | None) -> None:
    for path, direction in reversed(list(spec or [])):
        docs.sort(key=lambda d, p=path: _sort_key(get_path(d, p)), reverse=direction < 0)


def _set_path(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = cur[part] = {}
        cur = nxt
    cur[parts[-1]] = value


def _unset_path(doc: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    cur: Any = doc
    for part in parts[:-1]:
        cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is None:
            return
    if isinstance(cur, dict):
        cur.pop(parts[-1], None)


def apply_update(doc: dict[str, Any], update: Mapping[str, Any]) -> dict[str, Any]:
    out = roundtrip(doc)
    for op, fields in update.items():
        if op == "$set":
            for path, value in fields.items():
                _set_path(out, path, value)
        elif op == "$unset":
            for path in fields:
                _unset_path(out, path)
        elif op == "$min":
            for path, value in fields.items():
                cur = get_path(out, path)
                if cur is _MISSING or cur is None or value < cur:
                    _set_path(out, path, value)
        else:
            raise NotImplementedError(op)
    return out


@dataclass
class Result:
    matched_count: int = 0
    modified_count: int = 0
    upserted_id: Any = None
    deleted_count: int = 0
    inserted_id: Any = None


class FakeCursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def sort(self, spec: Sequence[tuple[str, int]]) -> FakeCursor:
        sort_docs(self._docs, spec)
        return self

    def limit(self, n: int) -> FakeCursor:
        if n:
            self._docs = self._docs[:n]
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        assert length is None, "MongoStore always asks for the whole cursor"
        return [roundtrip(d) for d in self._docs]

    def __aiter__(self) -> FakeCursor:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if not self._docs:
            raise StopAsyncIteration
        return roundtrip(self._docs.pop(0))


@dataclass
class FakeCollection:
    name: str
    server: FakeServer
    docs: dict[Any, dict[str, Any]] = field(default_factory=dict)
    indexes: dict[str, tuple[list[tuple[str, int]], dict[str, Any]]] = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    timeseries: dict[str, Any] | None = None
    created: bool = False
    options: dict[str, Any] = field(default_factory=dict)
    _auto_id: int = 0
    # unique index name -> {key tuple: _id}; kept in step with ``docs`` so the duplicate
    # check is O(1) instead of a scan of the collection per write (test speed, H2)
    _uniq: dict[str, dict[tuple[str, ...], Any]] = field(default_factory=dict)

    # ------------------------------------------------------------ helpers
    def _log(self, op: str, **args: Any) -> None:
        self.server.check(op, self.name)
        self.server.calls.append((op, self.name, args))

    @staticmethod
    def _ukey(doc: Mapping[str, Any], keys: list[tuple[str, int]]) -> tuple[str, ...]:
        return tuple(repr(get_path(doc, p)) for p, _ in keys)

    def _unique_indexes(self) -> list[tuple[str, list[tuple[str, int]]]]:
        return [(n, k) for n, (k, o) in self.indexes.items() if o.get("unique")]

    def _check_unique(self, doc: Mapping[str, Any], skip_id: Any = _MISSING) -> None:
        for name, keys in self._unique_indexes():
            other_id = self._uniq.get(name, {}).get(self._ukey(doc, keys), _MISSING)
            if other_id is not _MISSING and other_id != skip_id:
                key = self._ukey(doc, keys)
                raise DuplicateKeyError(f"E11000 duplicate key {name} {key}", 11000)

    def _unindex(self, doc_id: Any) -> None:
        old = self.docs.get(doc_id)
        if old is None:
            return
        for name, keys in self._unique_indexes():
            m = self._uniq.get(name, {})
            k = self._ukey(old, keys)
            if m.get(k, _MISSING) == doc_id:
                del m[k]

    def _index(self, doc: Mapping[str, Any]) -> None:
        for name, keys in self._unique_indexes():
            self._uniq.setdefault(name, {})[self._ukey(doc, keys)] = doc["_id"]

    def _validate(self, doc: Mapping[str, Any]) -> None:
        missing = [f for f in self.required if f not in doc]
        if missing:
            raise WriteError(f"Document failed validation: missing {missing}", 121)

    def _store(self, doc: Mapping[str, Any], skip_id: Any = _MISSING) -> Any:
        stored = roundtrip(doc)
        if "_id" not in stored:
            self._auto_id += 1
            stored["_id"] = f"auto{self._auto_id}"
        if self.timeseries is None:
            if stored["_id"] in self.docs and stored["_id"] != skip_id:
                raise DuplicateKeyError(f"E11000 duplicate key _id {stored['_id']}", 11000)
            self._check_unique(stored, skip_id)
            self._validate(stored)
        self._unindex(stored["_id"])
        self.docs[stored["_id"]] = stored
        self._index(stored)
        return stored["_id"]

    def _find(self, query: Mapping[str, Any]) -> list[dict[str, Any]]:
        if len(query) == 1 and "_id" in query and not isinstance(query["_id"], Mapping):
            d = self.docs.get(query["_id"])  # primary-key lookup, like the server
            return [d] if d is not None else []
        return [d for d in self.docs.values() if matches(d, query)]

    # ------------------------------------------------------------ index admin
    async def create_index(self, keys: list[tuple[str, int]], **opts: Any) -> str:
        self._log("create_index", keys=list(keys), **opts)
        name = opts.get("name") or "_".join(f"{k}_{d}" for k, d in keys)
        old = self.indexes.get(name)
        if old is not None and (old[0] != list(keys) or old[1] != opts):
            raise OperationFailure(f"index {name} exists with different options", 85)
        self.indexes[name] = (list(keys), dict(opts))
        if opts.get("unique"):
            m = self._uniq.setdefault(name, {})
            for d in self.docs.values():
                k = self._ukey(d, list(keys))
                if k in m and m[k] != d["_id"]:
                    raise DuplicateKeyError(f"E11000 duplicate key {name} {k}", 11000)
                m[k] = d["_id"]
        return str(name)

    async def index_information(self) -> dict[str, Any]:
        self._log("index_information")
        out: dict[str, Any] = {"_id_": {"key": [("_id", 1)]}} if self.created or self.docs else {}
        out.update({n: {"key": k, **o} for n, (k, o) in self.indexes.items()})
        return out

    async def list_search_indexes(self, name: str | None = None) -> FakeCursor:
        self._log("list_search_indexes", name=name)
        if not self.server.atlas:
            raise OperationFailure("$listSearchIndexes stage is only allowed on Atlas", 6047401)
        if self.server.vector_index and self.name == "articles":
            return FakeCursor([{"name": name, "type": "vectorSearch", "queryable": True}])
        return FakeCursor([])

    async def create_search_index(self, model: Any) -> str:
        self._log("create_search_index", document=dict(model.document))
        self.server.vector_index = True
        return str(model.document["name"])

    # ------------------------------------------------------------ writes
    async def insert_one(self, doc: Mapping[str, Any]) -> Result:
        self._log("insert_one", document=dict(doc))
        return Result(inserted_id=self._store(doc))

    async def insert_many(self, docs: Iterable[Mapping[str, Any]], ordered: bool = True) -> Result:
        items = list(docs)
        self._log("insert_many", documents=items, ordered=ordered)
        for d in items:
            self._store(d)
        return Result()

    async def replace_one(
        self, query: Mapping[str, Any], doc: Mapping[str, Any], upsert: bool = False
    ) -> Result:
        self._log("replace_one", filter=dict(query), replacement=dict(doc), upsert=upsert)
        return self._replace(query, doc, upsert)

    def _replace(self, query: Mapping[str, Any], doc: Mapping[str, Any], upsert: bool) -> Result:
        found = self._find(query)
        if found:
            old_id = found[0]["_id"]
            new = {**doc, "_id": old_id}
            self._store(new, skip_id=old_id)
            return Result(matched_count=1, modified_count=1)
        if not upsert:
            return Result()
        new_id = self._store(doc)
        return Result(upserted_id=new_id)

    async def bulk_write(self, ops: Sequence[Any], ordered: bool = True) -> Result:
        self._log("bulk_write", ops=[type(o).__name__ for o in ops], ordered=ordered)
        for op in ops:
            assert isinstance(op, ReplaceOne)
            self._replace(op._filter, op._doc, bool(op._upsert))
        return Result()

    async def update_one(self, query: Mapping[str, Any], update: Mapping[str, Any]) -> Result:
        self._log("update_one", filter=dict(query), update=dict(update))
        found = self._find(query)
        if not found:
            return Result()
        old = found[0]
        new = apply_update(old, update)
        self._store(new, skip_id=old["_id"])
        return Result(matched_count=1, modified_count=1)

    async def update_many(self, query: Mapping[str, Any], update: Mapping[str, Any]) -> Result:
        self._log("update_many", filter=dict(query), update=dict(update))
        found = self._find(query)
        new_docs = [apply_update(d, update) for d in found]
        for d in new_docs:  # validate all first: the server would stop at the first failure
            self._validate(d)
        for d in new_docs:
            self._store(d, skip_id=d["_id"])
        return Result(matched_count=len(found), modified_count=len(found))

    async def delete_many(self, query: Mapping[str, Any]) -> Result:
        self._log("delete_many", filter=dict(query))
        found = self._find(query)
        for d in found:
            self._unindex(d["_id"])
            del self.docs[d["_id"]]
        return Result(deleted_count=len(found))

    # ------------------------------------------------------------ reads
    def find(
        self,
        query: Mapping[str, Any] | None = None,
        sort: Sequence[tuple[str, int]] | None = None,
        limit: int = 0,
    ) -> FakeCursor:
        self._log("find", filter=dict(query or {}), sort=list(sort or []), limit=limit)
        docs = self._find(query or {})
        sort_docs(docs, sort)
        if limit:
            docs = docs[:limit]
        return FakeCursor(docs)

    async def find_one(
        self, query: Mapping[str, Any] | None = None, sort: Sequence[tuple[str, int]] | None = None
    ) -> dict[str, Any] | None:
        self._log("find_one", filter=dict(query or {}), sort=list(sort or []))
        docs = self._find(query or {})
        sort_docs(docs, sort)
        return roundtrip(docs[0]) if docs else None

    async def aggregate(self, pipeline: Sequence[Mapping[str, Any]]) -> FakeCursor:
        self._log("aggregate", pipeline=list(pipeline))
        first = pipeline[0]
        if "$vectorSearch" not in first:
            raise NotImplementedError("only $vectorSearch pipelines are emulated")
        if not self.server.atlas:
            raise OperationFailure("$vectorSearch is not allowed", 6047401)
        vs = first["$vectorSearch"]
        if not self.server.vector_index:
            return FakeCursor([])  # Atlas answers an unknown index with no results
        q = [float(x) for x in vs["queryVector"]]
        qn = math.sqrt(sum(x * x for x in q))
        scored = []
        for d in self._find(vs.get("filter") or {}):
            emb = d.get("embedding")
            if isinstance(emb, Binary):
                v = [float(x) for x in emb.as_vector().data]
            elif isinstance(emb, list):
                v = [float(x) for x in emb]
            else:
                continue
            if len(v) != len(q):
                raise OperationFailure("vector field is indexed with a different dimension", 8)
            vn = math.sqrt(sum(x * x for x in v))
            if vn == 0 or not all(math.isfinite(x) for x in v):
                continue
            cos = sum(a * b for a, b in zip(q, v, strict=True)) / (qn * vn)
            scored.append((d, (1.0 + cos) / 2.0))
        scored.sort(key=lambda p: -p[1])
        out = []
        for d, s in scored[: int(vs["limit"])]:
            doc = roundtrip(d)
            for stage in pipeline[1:]:
                for k, v in stage.get("$set", {}).items():
                    if v == {"$meta": "vectorSearchScore"}:
                        doc[k] = s
            out.append(doc)
        return FakeCursor(out)


@dataclass
class FakeServer:
    """Shared state behind every client made by one :class:`FakeMongo` factory."""

    down: bool = False
    atlas: bool = True
    vector_index: bool = False
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    databases: dict[str, FakeDatabase] = field(default_factory=dict)
    on_call: Callable[[str, str], None] | None = None  # sees every call, even while down
    # ops answered with an OperationFailure as (code, message), e.g. {"collMod": (13, ...)}
    deny: dict[str, tuple[int, str]] = field(default_factory=dict)

    def check(self, op: str = "", collection: str = "") -> None:
        if self.on_call is not None:
            self.on_call(op, collection)
        if self.down:
            raise ConnectionFailure("fake mongo is down")
        if op in self.deny:
            code, msg = self.deny[op]
            raise OperationFailure(msg, code)

    def ops(self, op: str, collection: str | None = None) -> list[dict[str, Any]]:
        return [a for o, c, a in self.calls if o == op and (collection is None or c == collection)]


@dataclass
class FakeDatabase:
    name: str
    server: FakeServer
    collections: dict[str, FakeCollection] = field(default_factory=dict)

    def __getitem__(self, name: str) -> FakeCollection:
        coll = self.collections.get(name)
        if coll is None:  # Mongo creates collections on first write; reads see nothing
            coll = self.collections[name] = FakeCollection(name, self.server)
        return coll

    get_collection = __getitem__

    async def list_collection_names(self) -> list[str]:
        self.server.check("list_collection_names")
        self.server.calls.append(("list_collection_names", "", {}))
        return [n for n, c in self.collections.items() if c.docs or c.indexes or c.created]

    async def create_collection(self, name: str, **opts: Any) -> FakeCollection:
        self.server.check("create_collection", name)
        self.server.calls.append(("create_collection", name, dict(opts)))
        existing = self.collections.get(name)
        if existing is not None and existing.created:
            raise CollectionInvalid(f"collection {name} already exists")
        coll = self[name]
        coll.created = True
        coll.timeseries = opts.get("timeseries")
        coll.options = dict(opts)
        coll.required = _required(opts.get("validator"))
        return coll

    async def command(self, cmd: Mapping[str, Any]) -> dict[str, Any]:
        self.server.check(str(next(iter(cmd))))
        self.server.calls.append(("command", str(next(iter(cmd))), dict(cmd)))
        if "collMod" in cmd:
            coll = self[str(cmd["collMod"])]
            if "validator" in cmd:
                coll.required = _required(cmd["validator"])
                coll.options.update(
                    {k: v for k, v in cmd.items() if k != "collMod"},
                )
            return {"ok": 1.0}
        if "ping" in cmd:
            return {"ok": 1.0}
        raise NotImplementedError(str(cmd))


def _required(validator: Mapping[str, Any] | None) -> list[str]:
    if not validator:
        return []
    return list(validator.get("$jsonSchema", {}).get("required", []))


class _Admin:
    def __init__(self, server: FakeServer) -> None:
        self.server = server

    async def command(self, cmd: str | Mapping[str, Any]) -> dict[str, Any]:
        self.server.check()
        self.server.calls.append(("admin", str(cmd), {}))
        return {"ok": 1.0}


class FakeMongoClient:
    def __init__(self, server: FakeServer, uri: str, **kwargs: Any) -> None:
        self.server = server
        self.uri = uri
        self.kwargs = kwargs
        self.admin = _Admin(server)
        self.closed = False

    def __getitem__(self, name: str) -> FakeDatabase:
        db = self.server.databases.get(name)
        if db is None:
            db = self.server.databases[name] = FakeDatabase(name, self.server)
        return db

    async def close(self) -> None:
        self.closed = True


class FakeMongo:
    """``client_factory`` for ``MongoStore``: every client it makes shares one server, so a
    "restart" (a new MongoStore) sees the same data."""

    def __init__(
        self, *, atlas: bool = True, vector_index: bool = False, prepared: bool = True
    ) -> None:
        """``prepared``: ``db init`` already ran (collections, validators, indexes), as on
        Danny's cluster; the engine's own ``init()`` only checks."""
        self.server = FakeServer(atlas=atlas, vector_index=vector_index)
        self.clients: list[FakeMongoClient] = []
        if prepared:
            from newsengine.store.mongo import MongoStore

            run_sync(MongoStore("mongodb://fake", "newsengine", client_factory=self).setup())
            self.server.calls.clear()
            self.clients.clear()

    def __call__(self, uri: str, **kwargs: Any) -> FakeMongoClient:
        c = FakeMongoClient(self.server, uri, **kwargs)
        self.clients.append(c)
        return c

    @property
    def down(self) -> bool:
        return self.server.down

    @down.setter
    def down(self, value: bool) -> None:
        self.server.down = value

    def db(self, name: str = "newsengine") -> FakeDatabase:
        return self.server.databases[name]


def run_sync(coro: Any) -> Any:
    """Drive a coroutine that never really suspends (the fake has no I/O)."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    coro.close()
    raise RuntimeError("coroutine suspended; it needs an event loop")


def utc_ms(t: datetime) -> datetime:
    """``t`` as Mongo returns it: UTC, millisecond precision."""
    return t.replace(microsecond=t.microsecond // 1000 * 1000)
