"""Memcached and DynamoDB specifics: key handling, expiry arithmetic, protocol failures, atomic counters."""
import asyncio
import json
import secrets
import time

import pytest

from kitsune.cache.stores import MISSING, DynamoDbStore, MemcachedStore
from kitsune.support.aws import AwsClient, AwsError


async def create_table(aws, **kwargs):
    name = f"t{secrets.token_hex(4)}"
    key = kwargs.get("key", "key")
    await AwsClient(aws, "dynamodb").request("POST", aws["endpoint"] + "/", headers={"Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": "DynamoDB_20120810.CreateTable"},
                                             body=json.dumps({"TableName": name, "KeySchema": [{"AttributeName": key, "KeyType": "HASH"}],
                                                              "AttributeDefinitions": [{"AttributeName": key, "AttributeType": "S"}], "BillingMode": "PAY_PER_REQUEST"}).encode())
    return name


@pytest.fixture
async def memcached():
    store = MemcachedStore(port=51211, timeout=3)
    yield store
    await store.flush()
    await store.close()


def test_memcached_keys_are_made_safe_and_expiries_follow_its_rules():
    key = MemcachedStore._key
    assert key("plain:key") == "plain:key" and key("has space").startswith("h:") and key("new\nline").startswith("h:") and key("é").startswith("h:") and key("x" * 201).startswith("h:")
    assert len(key("x" * 5000)) < 80 and key("a b") == key("a b") and key("a b") != key("a c")
    exptime = MemcachedStore._exptime
    assert exptime(None) == 0 and exptime(0) == 1 and exptime(90) == 90
    assert abs(exptime(60 * 60 * 24 * 31) - (time.time() + 60 * 60 * 24 * 31)) < 5          # beyond 30 days memcached expects an absolute timestamp


async def test_memcached_round_trips_awkward_keys_and_values(memcached):
    for key in ("has space", "new\nline", "ünï", "x" * 400):
        await memcached.put(key, {"k": key}, 60)
        assert await memcached.get(key) == {"k": key}
    await memcached.put("long", "v", 60 * 60 * 24 * 40)
    assert await memcached.get("long") == "v" and 3.4e6 < await memcached.ttl("long") <= 3.5e6
    assert await memcached.ttl("nope") is None and await memcached.get("nope") is MISSING
    await memcached.put("forever", 1, None)
    assert await memcached.ttl("forever") is None


async def test_memcached_replaces_expired_entries_on_add_and_keeps_counters_exact(memcached):
    await memcached.put("short", "old", 1)
    await asyncio.sleep(1.2)
    assert await memcached.add("short", "new", 30) is True and await memcached.get("short") == "new"
    assert await memcached.add("short", "again", 30) is False
    assert await memcached.increment("c", 5, 60) == 5 and await memcached.increment("c", 1, 60) == 6 and 0 < await memcached.ttl("c") <= 60
    await memcached.put("expired-counter", 10, 1)
    await asyncio.sleep(1.2)
    assert await memcached.increment("expired-counter", 1, 60) == 1
    assert await memcached.forget("c") is True and await memcached.forget("c") is False
    await memcached.flush()
    assert await memcached.get("short") is MISSING


async def test_memcached_gives_up_after_persistent_cas_conflicts(memcached, monkeypatch):
    await memcached.put("hot", 1, 60)
    real = memcached._exchange

    async def conflicting(request, expect_value=False):
        if request.startswith(b"cas "):
            return ["EXISTS"], b""
        return await real(request, expect_value)

    monkeypatch.setattr(memcached, "_exchange", conflicting)
    with pytest.raises(RuntimeError, match="too much contention"):
        await memcached.increment("hot", 1, 60)


async def test_memcached_connection_failures_and_unexpected_replies(memcached, monkeypatch):
    await memcached.put("k", 1, 60)
    memcached._writer.close()                                                                      # reconnects transparently
    assert await memcached.get("k") == 1
    dead = MemcachedStore(port=1, timeout=1)
    with pytest.raises(OSError):
        await dead.get("k")
    async def odd(request, expect_value=False):
        return ["SERVER_ERROR", "out of memory"], b""

    monkeypatch.setattr(memcached, "_exchange", odd)
    with pytest.raises(RuntimeError, match="SERVER_ERROR"):
        await memcached.put("k", 1, 60)
    monkeypatch.undo()
    memcached._reader.readline = lambda: (_ for _ in ()).throw(ConnectionResetError("reset"))
    with pytest.raises(ConnectionResetError):
        await memcached.get("k")


async def test_dynamodb_values_types_expiry_and_flush(aws):
    table = await create_table(aws, key="pk")
    store = DynamoDbStore({**aws, "table": table, "attributes": {"key": "pk", "value": "payload", "expiration": "ttl"}})
    for value in (5, -3, 1.5, "text", [1, {"a": None}], True, None, {"nested": {"k": [1, 2]}}):
        await store.put("k", value, 60)
        assert await store.get("k") == value
    await store.put("short", "x", 1)
    assert 0 < await store.ttl("short") <= 1 and await store.ttl("missing") is None
    await store.put("forever", 1, None)
    assert await store.ttl("forever") is None
    await asyncio.sleep(1.2)
    assert await store.get("short") is MISSING and await store.forget("short") is False and await store.forget("forever") is True
    assert await store.add("short", "reborn", 30) is True and await store.add("short", "again", 30) is False
    assert await store.increment("counter", 2, 60) == 2 and await store.increment("counter", 3, 60) == 5
    await store.put("expiring-counter", 9, 1)
    await asyncio.sleep(1.2)
    assert await store.increment("expiring-counter", 1, 60) == 1
    for i in range(60):
        await store.put(f"bulk{i}", i, 60)
    await store.flush()
    assert await store.get("bulk59") is MISSING and await store.get("counter") is MISSING


async def test_dynamodb_errors_are_not_swallowed(aws):
    table = await create_table(aws)
    store = DynamoDbStore({**aws, "table": table})
    await store.put("text", "not a number", 60)
    with pytest.raises(AwsError):
        await store.increment("text", 1, 60)                                                       # ADD needs a number: a real error, not a conflict
    broken = DynamoDbStore({**aws, "table": "no-such-table"})
    for call in (broken.get("k"), broken.put("k", 1, 1), broken.add("k", 1, 1), broken.flush()):
        with pytest.raises(AwsError):
            await call


async def test_dynamodb_increment_gives_up_when_the_counter_keeps_vanishing(aws, monkeypatch):
    table = await create_table(aws)
    store = DynamoDbStore({**aws, "table": table})

    async def lose_every_race(key, value, ttl):
        return False

    monkeypatch.setattr(store, "add", lose_every_race)
    with pytest.raises(RuntimeError, match="too much contention"):
        await store.increment("never-created", 1, 60)
