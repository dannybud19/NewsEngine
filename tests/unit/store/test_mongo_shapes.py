"""MongoStore query, update and admin shapes, checked on the fake client (BUILD_PLAN P9b).

The contract suite (tests/contract) proves behaviour; these tests pin the exact commands Mongo
receives: collections, validators, indexes, ``$vectorSearch``, compaction and O-67 merges.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from bson.binary import Binary, BinaryVectorDtype
from pymongo.errors import WriteError

from newsengine.models import (
    Alert,
    AlertKind,
    Article,
    ReferenceType,
    Session,
    Tier,
)
from newsengine.store.mongo import (
    INDEXES,
    VALIDATORS,
    MongoStore,
    article_from_doc,
    article_to_doc,
    vector_index_definition,
)
from tests.fakes.fake_mongo import FakeMongo

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def make(**kw: Any) -> tuple[MongoStore, FakeMongo]:
    fake = FakeMongo(prepared=False, **kw)
    return MongoStore("mongodb://fake", "newsengine", client_factory=fake), fake


def art(n: int, emb: list[float] | None = None, **kw: Any) -> Article:
    base: dict[str, Any] = dict(
        canonical_url=f"https://reuters.com/a{n}",
        provider_ids=[f"finnhub:{n}"],
        outlet_id="reuters",
        title=f"Headline {n}",
        title_norm=f"headline {n}",
        one_line=f"One line {n}",
        snippet="snippet",
        published_at=NOW - timedelta(hours=1),
        seen_at=NOW - timedelta(hours=1),
        tickers=["NVDA"],
        embedding=emb,
    )
    base.update(kw)
    return Article(**base)


def alert(n: int, **kw: Any) -> Alert:
    base: dict[str, Any] = dict(
        id=f"al{n}",
        seq=n,
        tier=Tier.INTERRUPT,
        kind=AlertKind.NEWS_AND_MOVE,
        tickers=["NVDA"],
        story_id=f"s{n}",
        session_day=date(2026, 12, 17),
        ref_price=136.0,
        reference_type=ReferenceType.PREV_REGULAR_CLOSE,
        session=Session.REGULAR,
        reason="reason",
        url="https://reuters.com/x",
        created_at=NOW,
        updated_at=NOW,
    )
    base.update(kw)
    return Alert(**base)


# ------------------------------------------------------------------ init


async def test_init_creates_time_series_with_ttl() -> None:
    store, fake = make()
    await store.setup()
    [ts] = [a for o, c, a in fake.server.calls if o == "create_collection" and c == "price_ticks"]
    assert ts == {
        "timeseries": {"timeField": "ts", "metaField": "meta", "granularity": "seconds"},
        "expireAfterSeconds": 1209600,
    }
    # the client is made lazily, tz-aware, with a short server selection timeout
    [client] = fake.clients
    assert client.kwargs["tz_aware"] is True
    assert client.kwargs["serverSelectionTimeoutMS"] == 5000


async def test_validators_on_forever_fields() -> None:
    store, fake = make()
    await store.setup()
    created = {c: a for o, c, a in fake.server.calls if o == "create_collection"}
    required = {
        "articles": {"url", "headline", "one_line", "published_at"},
        "stories": {"headline", "one_line", "sources"},
        "alerts": {"reason", "url", "sources", "created_at"},
    }
    for name, fields in required.items():
        opts = created[name]
        assert opts["validationLevel"] == "moderate"
        assert opts["validationAction"] == "error"
        assert set(opts["validator"]["$jsonSchema"]["required"]) == fields
    sources = VALIDATORS["stories"]["$jsonSchema"]["properties"]["sources"]
    assert sources["items"]["required"] == ["url", "headline"]


async def test_alerts_dedupe_key_unique_index() -> None:
    """O-38: the unique dedupe_key index is the store-side backstop for add_alert."""
    store, fake = make()
    await store.setup()
    idx = [a for a in fake.server.ops("create_index", "alerts") if a["name"] == "dedupe_key_unique"]
    assert idx == [{"keys": [("dedupe_key", 1)], "name": "dedupe_key_unique", "unique": True}]
    assert await store.add_alert(alert(1)) is True
    assert await store.add_alert(alert(1, id="other")) is False  # same key, other _id
    assert await store.add_alert(alert(1, story_id="s9")) is False  # same _id


async def test_ttl_indexes() -> None:
    store, fake = make()
    await store.setup()
    ttl = {
        (c, a["name"]): a["expireAfterSeconds"]
        for o, c, a in fake.server.calls
        if o == "create_index" and "expireAfterSeconds" in a
    }
    assert ttl == {
        ("price_bars", "expire_at_ttl"): 0,
        ("digests", "expire_at_ttl"): 0,
        ("retention_runs", "started_at_ttl"): 90 * 86400,
    }


async def test_setup_idempotent() -> None:
    """The second setup() creates nothing, re-applies validators with collMod, and repeats
    the same named indexes (a server no-op)."""
    store, fake = make()
    await store.setup()
    first = list(fake.server.calls)
    fake.server.calls.clear()
    await store.setup()
    second = fake.server.calls
    assert not [c for c in second if c[0] == "create_collection"]
    mods = {a["collMod"] for o, _, a in second if o == "command"}
    assert mods == set(VALIDATORS)
    assert [c for c in second if c[0] == "create_index"] == [
        c for c in first if c[0] == "create_index"
    ]
    assert sum(len(v) for v in INDEXES.values()) == len(
        [c for c in second if c[0] == "create_index"]
    )


async def test_validator_refuses_removing_forever_field() -> None:
    """The backstop: even a buggy update that drops a forever field is refused by Mongo."""
    store, _fake = make()
    await store.setup()
    await store.upsert_article(art(1))
    with pytest.raises(WriteError):
        await store.db["articles"].update_many({}, {"$unset": {"one_line": ""}})


# ------------------------------------------------------------------ documents


async def test_embeddings_stored_as_binary_float32() -> None:
    store, fake = make()
    await store.setup()
    await store.upsert_article(art(1, [0.25, -0.5, 1.0]))
    doc = fake.db()["articles"].docs[art(1).id]
    assert isinstance(doc["embedding"], Binary)
    assert doc["embedding"].subtype == 9  # BSON vector
    assert doc["embedding"].as_vector().dtype == BinaryVectorDtype.FLOAT32
    got = await store.find_exact(None, art(1).id, "")
    assert got is not None and got.embedding == [0.25, -0.5, 1.0]


def test_article_document_names_forever_fields() -> None:
    a = art(1, [1.0, 0.0])
    doc = article_to_doc(a)
    assert doc["_id"] == a.id
    assert doc["url"] == a.canonical_url and doc["headline"] == a.title
    assert "canonical_url" not in doc and "title" not in doc
    assert doc["title_key"] == a.title_key
    back = article_from_doc(doc)
    assert back.model_dump(exclude={"embedding"}) == a.model_dump(exclude={"embedding"})


async def test_alert_document_shape() -> None:
    store, fake = make()
    await store.setup()
    await store.add_alert(alert(1, tickers=["nvda"], seq=None))
    doc = fake.db()["alerts"].docs["al1"]
    assert doc["dedupe_key"] == alert(1).dedupe_key
    assert doc["tickers_uc"] == ["NVDA"]
    assert doc["seq_order"] == 2**62  # unsequenced rows sort last, like InMemoryStore
    assert doc["session_day"] == "2026-12-17"  # dates as ISO strings
    assert doc["tier"] == "interrupt"  # enums as values
    [got] = await store.alerts()
    assert got == alert(1, tickers=["nvda"], seq=None)


async def test_alerts_query_shape() -> None:
    store, fake = make()
    await store.setup()
    fake.server.calls.clear()
    await store.alerts(
        since=NOW, symbol="nvda", after_seq=3, limit=7, tiers=[Tier.DIGEST, Tier.INTERRUPT]
    )
    [find] = fake.server.ops("find", "alerts")
    assert find == {
        "filter": {
            "created_at": {"$gte": NOW},
            "tickers_uc": "NVDA",
            "seq": {"$gt": 3},
            "tier": {"$in": ["digest", "interrupt"]},
        },
        "sort": [("seq_order", 1), ("created_at", 1), ("_id", 1)],
        "limit": 7,
    }
    assert await store.alerts(limit=0) == []  # Mongo's limit(0) means "all": never sent


async def test_update_alert_merges_delivered_with_min() -> None:
    """O-67: one update_one; marks merge with $min, never $set over the whole dict."""
    store, fake = make()
    await store.setup()
    a = alert(1)
    await store.add_alert(a)
    a.delivered = {"digest": NOW}
    fake.server.calls.clear()
    await store.update_alert(a)
    [upd] = fake.server.ops("update_one", "alerts")
    # Round 8: the filter also names the creation time, so only this very alert matches
    # (until then the test expected the id alone).
    assert upd["filter"] == {"_id": "al1", "created_at": a.created_at}
    assert upd["update"]["$min"] == {"delivered.digest": NOW}
    assert "delivered" not in upd["update"]["$set"]
    bad = alert(1)
    bad.delivered = {"a.b": NOW}
    with pytest.raises(ValueError):
        await store.update_alert(bad)


async def test_update_alert_key_clash_is_value_error() -> None:
    store, _ = make()
    await store.setup()
    await store.add_alert(alert(1))
    await store.add_alert(alert(2))
    moved = alert(2, story_id="s1")  # now has al1's dedupe key
    with pytest.raises(ValueError):
        await store.update_alert(moved)


# ------------------------------------------------------------------ similar [O-22]


async def test_vector_search_pipeline() -> None:
    store, fake = make(vector_index=True)
    await store.setup()
    await store.upsert_article(art(1, [1.0, 0.0]))
    since = NOW - timedelta(hours=72)
    fake.server.calls.clear()
    got = await store.similar("NVDA", [1.0, 0.0], since, k=10)
    [agg] = fake.server.ops("aggregate", "articles")
    vs = agg["pipeline"][0]["$vectorSearch"]
    assert vs == {
        "index": "articles_embedding",
        "path": "embedding",
        "queryVector": [1.0, 0.0],
        "exact": True,
        "filter": {"tickers": "NVDA", "published_at": {"$gte": since}},
        "limit": 10,
    }
    assert agg["pipeline"][1] == {"$set": {"_score": {"$meta": "vectorSearchScore"}}}
    # Atlas scores cosine as (1 + cos) / 2; the store reports the plain cosine
    assert [(a.id, s) for a, s in got] == [(art(1).id, pytest.approx(1.0))]


async def test_vector_index_missing_falls_back_to_numpy() -> None:
    store, fake = make(vector_index=False)
    await store.setup()
    await store.upsert_article(art(1, [1.0, 0.0]))
    await store.upsert_article(art(2, [0.0, 1.0]))
    got = await store.similar("NVDA", [1.0, 0.0], NOW - timedelta(hours=72), k=1)
    assert [a.id for a, _ in got] == [art(1).id]
    assert not fake.server.ops("aggregate")  # never asked for $vectorSearch
    assert fake.server.ops("find", "articles")[-1]["filter"] == {
        "tickers": "NVDA",
        "published_at": {"$gte": NOW - timedelta(hours=72)},
    }


async def test_plain_mongod_without_search_falls_back() -> None:
    """A local mongod without Atlas Search errors on $listSearchIndexes: fall back."""
    store, _fake = make(atlas=False)
    await store.setup()
    await store.upsert_article(art(1, [1.0, 0.0]))
    got = await store.similar("NVDA", [1.0, 0.0], NOW - timedelta(hours=72))
    assert [a.id for a, _ in got] == [art(1).id]
    assert await store.vector_index_ready() is False


async def test_vector_search_error_falls_back_and_remembers() -> None:
    store, _fake = make(vector_index=True)
    await store.setup()
    await store.upsert_article(art(1, [1.0, 0.0, 0.0]))
    # a query with other dims: Atlas errors, the store falls back (and raises like numpy)
    with pytest.raises(ValueError, match="dims"):
        await store.similar("NVDA", [1.0, 0.0], NOW - timedelta(hours=72))
    assert await store.vector_index_ready() is False
    assert await store.vector_index_ready(refresh=True) is True


async def test_create_vector_index_definition() -> None:
    store, fake = make()
    await store.setup()
    assert await store.create_vector_index() == "articles_embedding"
    [call] = fake.server.ops("create_search_index", "articles")
    assert call["document"] == {
        "name": "articles_embedding",
        "type": "vectorSearch",
        "definition": vector_index_definition(384),
    }
    assert vector_index_definition(384)["fields"][0] == {
        "type": "vector",
        "path": "embedding",
        "numDimensions": 384,
        "similarity": "cosine",
    }


# ------------------------------------------------------------------ retention


async def test_compact_is_one_update_many_per_step() -> None:
    store, fake = make()
    await store.setup()
    for n in range(3):
        await store.upsert_article(art(n, [1.0, 0.0], published_at=NOW - timedelta(days=20)))
    fake.server.calls.clear()
    cutoff = NOW - timedelta(days=14)
    n = await store.compact("articles", 0, 1, cutoff, ["snippet", "embedding", "raw"])
    assert n == 3
    assert [o for o, _, _ in fake.server.calls] == ["update_many"]
    [upd] = fake.server.ops("update_many", "articles")
    assert upd == {
        "filter": {"tier": 0, "published_at": {"$lt": cutoff}},
        "update": {"$set": {"tier": 1}, "$unset": {"snippet": "", "embedding": "", "raw": ""}},
    }
    # alerts use their own tier field
    q, u = MongoStore.compact_ops("alerts", 2, 3, cutoff, ["delivered"])
    assert q == {"tier_retention": 2, "created_at": {"$lt": cutoff}}
    assert u == {"$set": {"tier_retention": 3}, "$unset": {"delivered": ""}}
    # nothing to unset: no empty $unset (Mongo refuses one)
    assert "$unset" not in MongoStore.compact_ops("stories", 2, 3, cutoff, [])[1]


async def test_expire_deletes_due_rows() -> None:
    store, fake = make()
    await store.setup()
    fake.server.calls.clear()
    await store.expire(NOW)
    deletes = {c: a["filter"] for o, c, a in fake.server.calls if o == "delete_many"}
    assert deletes == {
        "price_bars": {"expire_at": {"$lt": NOW}},
        "digests": {"expire_at": {"$lt": NOW}},
        "price_ticks": {"ts": {"$lt": NOW - timedelta(days=14)}},
    }


async def test_ping_and_close() -> None:
    store, fake = make()
    assert await store.ping() is True
    fake.down = True
    assert await store.ping() is False
    fake.down = False
    await store.close()
    assert fake.clients[0].closed
    await store.close()  # twice is fine


async def test_init_is_read_only_and_reports_missing() -> None:
    """Engine start never needs admin rights: init() only lists collections and indexes."""
    store, fake = make()
    await store.init()  # nothing set up yet
    ops = {o for o, _, _ in fake.server.calls}
    assert ops <= {"list_collection_names", "index_information"}
    assert "collection alerts" in store.missing
    await store.setup()
    fake.server.calls.clear()
    fake.server.deny = {
        "collMod": (13, "not authorized"),
        "create_collection": (13, "not authorized"),
        "create_index": (13, "not authorized"),
    }
    await store.init()  # a readWrite-only user: fine
    assert store.missing == []
    assert not [c for c in fake.server.calls if c[0] in ("command", "create_index")]
    del fake.db()["alerts"].indexes["dedupe_key_unique"]
    await store.init()
    assert store.missing == ["index alerts.dedupe_key_unique"]


async def test_vector_index_rechecked_after_interval() -> None:
    """A failed or missing index is probed again after vector_recheck_s, not only on restart."""
    from newsengine.clock import FakeClock

    clock = FakeClock(NOW)
    fake = FakeMongo(vector_index=False)
    store = MongoStore("mongodb://fake", "newsengine", client_factory=fake, clock=clock)
    await store.init()
    await store.upsert_article(art(1, [1.0, 0.0]))
    since = NOW - timedelta(hours=72)
    await store.similar("NVDA", [1.0, 0.0], since)
    fake.server.vector_index = True  # Danny creates the index while the engine runs
    await store.similar("NVDA", [1.0, 0.0], since)
    assert not fake.server.ops("aggregate")  # cached "missing" for now
    clock.advance(601)
    await store.similar("NVDA", [1.0, 0.0], since)
    assert len(fake.server.ops("aggregate")) == 1  # picked up
    # without a clock: every RECHECK_CALLS calls
    fake2 = FakeMongo(vector_index=False)
    s2 = MongoStore("mongodb://fake", "newsengine", client_factory=fake2)
    await s2.init()
    await s2.upsert_article(art(1, [1.0, 0.0]))
    await s2.similar("NVDA", [1.0, 0.0], since)
    fake2.server.vector_index = True
    for _ in range(60):
        await s2.similar("NVDA", [1.0, 0.0], since)
    assert fake2.server.ops("aggregate")
