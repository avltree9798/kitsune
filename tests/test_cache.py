"""Cache stores (memory/file/database/redis), the Repository API, tags, locks and cross-process rate limiting."""
import asyncio
import datetime as dt
import json
import secrets

import pytest

from kitsune.cache import CacheManager, DatabaseStore, FileStore, LockTimeoutException, MemoryStore, RedisStore, Repository
from kitsune.cache.stores import MISSING, Store
from kitsune.facades import Cache, Route
from kitsune.support.aws import AwsClient

STORES = ["memory", "file", "database", "redis", "memcached", "dynamodb"]


@pytest.fixture(params=STORES)
async def repo(request, app, client, tmp_path, aws):
    """A Repository on each store type (the `client` fixture migrates the database for the database store)."""
    if request.param == "memory":
        store = MemoryStore()
    elif request.param == "file":
        store = FileStore(str(tmp_path / "cache"))
    elif request.param == "database":
        store = DatabaseStore(app.make("db"))
    elif request.param == "memcached":
        from kitsune.cache.stores import MemcachedStore

        store = MemcachedStore(port=51211)
    elif request.param == "dynamodb":
        from kitsune.cache.stores import DynamoDbStore

        table = f"cache{secrets.token_hex(4)}"
        await AwsClient(aws, "dynamodb").request("POST", aws["endpoint"] + "/", headers={"Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": "DynamoDB_20120810.CreateTable"},
                                                 body=json.dumps({"TableName": table, "KeySchema": [{"AttributeName": "key", "KeyType": "HASH"}],
                                                                  "AttributeDefinitions": [{"AttributeName": "key", "AttributeType": "S"}], "BillingMode": "PAY_PER_REQUEST"}).encode())
        store = DynamoDbStore({**aws, "table": table})
    else:
        store = RedisStore(port=56379, prefix=f"t{secrets.token_hex(4)}:")
    repo = Repository(store, "app")
    yield repo
    await repo.flush()
    if hasattr(store, "close"):
        await store.close()


async def test_basic_operations(repo):
    assert await repo.get("k", "dflt") == "dflt" and await repo.get("k", lambda: "lazy") == "lazy" and await repo.missing("k")
    await repo.put("k", {"a": [1, 2]}, 60)
    assert await repo.get("k") == {"a": [1, 2]} and await repo.has("k")
    assert await repo.add("k", "x") is False and await repo.add("new", "y") is True and await repo.get("new") == "y"
    assert await repo.pull("k") == {"a": [1, 2]} and await repo.has("k") is False and await repo.pull("k", "gone") == "gone"
    await repo.put_many({"a": 1, "b": 2})
    assert await repo.get_many(["a", "b", "zz"]) == {"a": 1, "b": 2, "zz": None}
    await repo.forever("f", "x")
    assert await repo.forget("f") is True and await repo.forget("f") is False and await repo.delete("a") is True
    await repo.put("none", None)
    assert await repo.has("none") is True and await repo.get("none", "d") is None          # a stored None is not "missing"
    await repo.flush()
    assert await repo.missing("b")


async def test_ttl_accepts_seconds_timedeltas_and_datetimes_and_expires(repo):
    await repo.put("s", 1, 1)
    await repo.put("td", 1, dt.timedelta(seconds=1))
    await repo.put("dt", 1, dt.datetime.now() + dt.timedelta(seconds=1))
    await repo.put("forever", 1)
    assert all([await repo.has("s"), await repo.has("td"), await repo.has("dt")])
    await asyncio.sleep(1.2)
    assert not any([await repo.has("s"), await repo.has("td"), await repo.has("dt")]) and await repo.has("forever")
    await repo.put("past", 1, dt.datetime.now() - dt.timedelta(hours=1))
    assert await repo.missing("past")


async def test_remember_runs_the_callback_once(repo):
    calls = []

    async def compute():
        calls.append(1)
        return {"v": 42}

    assert await repo.remember("r", 60, compute) == {"v": 42} and await repo.remember("r", 60, compute) == {"v": 42} and len(calls) == 1
    assert await repo.remember_forever("rf", lambda: "sync") == "sync" and await repo.sear("rf", lambda: "other") == "sync"


async def test_increment_is_atomic_under_concurrency(repo):
    results = await asyncio.gather(*[repo.increment("n") for _ in range(50)])
    assert sorted(results) == list(range(1, 51)) and await repo.get("n") == 50
    assert await repo.decrement("n", 10) == 40 and await repo.increment("fresh", 5, 60) == 5


async def test_add_has_exactly_one_winner_under_concurrency(repo):
    wins = await asyncio.gather(*[repo.add("once", i, 30) for i in range(20)])
    assert wins.count(True) == 1


async def test_locks_are_exclusive_owned_and_expire(repo):
    a, b = repo.lock("job", 30), repo.lock("job", 30)
    assert await a.acquire() is True and await b.acquire() is False and await a.is_owned_by_current_process()
    assert await b.release() is False and await a.release() is True and await b.acquire() is True        # a non-owner cannot release
    await b.force_release()
    assert await a.get(lambda: "ran") == "ran" and await a.get() is True and await a.release()
    other = repo.lock("job", 30)
    await other.acquire()
    assert await a.get(lambda: "never") is False
    await other.release()
    async with repo.lock("ctx", 30):
        assert await repo.lock("ctx", 30).acquire() is False
    assert await repo.lock("ctx", 30).acquire() is True
    with pytest.raises(LockTimeoutException):
        async with repo.lock("ctx", 30):
            pass


async def test_block_waits_for_release_and_times_out(repo):
    holder = repo.lock("wait", 30)
    await holder.acquire()
    waiter = repo.lock("wait", 30)
    with pytest.raises(LockTimeoutException):
        await waiter.block(0.15)
    asyncio.get_running_loop().call_later(0.1, lambda: asyncio.ensure_future(holder.release()))
    assert await waiter.block(2, lambda: "got it") == "got it"
    assert await repo.lock("fast", 30).block(1) is True


async def test_expired_lock_can_be_taken_over(repo):
    stale = repo.lock("short", 1)
    await stale.acquire()
    await asyncio.sleep(1.2)
    fresh = repo.lock("short", 30)
    assert await fresh.acquire() is True and await stale.release() is False                # the old owner cannot release the new lock


async def test_tags_namespace_keys_and_flush_only_their_own(repo):
    people, places = repo.tags("people"), repo.tags(["places"])
    await people.put("ann", 1, 60)
    await places.put("rome", 2, 60)
    await repo.put("plain", 3)
    assert await people.get("ann") == 1 and await people.has("ann") and await repo.get("ann") is None
    assert await repo.tags("people", "x").get("ann") is None                                  # a different tag set is a different namespace
    assert await people.add("ann", 9) is False and await people.add("bob", 9) is True
    assert await people.increment("count") == 1 and await people.remember("r", 60, lambda: "v") == "v"
    await people.forever("f", 1)
    assert await people.forget("f") is True and await people.delete("bob") is True
    await people.flush()
    assert await people.get("ann") is None and await people.get("r") is None
    assert await places.get("rome") == 2 and await repo.get("plain") == 3                      # other tags and untagged keys survive


async def test_flexible_serves_stale_while_one_caller_refreshes(repo):
    n = []

    def compute():
        n.append(1)
        return f"v{len(n)}"

    assert await repo.flexible("flex", (1, 30), compute) == "v1" and await repo.flexible("flex", (1, 30), compute) == "v1"
    await asyncio.sleep(1.2)
    assert await repo.flexible("flex", (1, 30), compute) == "v2"                               # stale: refreshed by this caller
    assert await repo.flexible("flex", (1, 30), compute) == "v2"
    await repo.lock("refresh:flex", 30).acquire()
    await asyncio.sleep(1.2)
    assert await repo.flexible("flex", (1, 30), compute) == "v2"                               # someone else is refreshing: serve stale


# ---- manager --------------------------------------------------------------------------------------------------------------------
async def test_cache_manager_builds_each_driver_and_proxies_to_the_default_store(app, tmp_path):
    cfg = app.make("config")
    cfg.set("cache.stores.file.path", str(tmp_path / "fc"))
    cfg.set("cache.stores.redis.port", 56379)
    manager = app.make("cache")
    assert isinstance(manager.store("memory").store, MemoryStore) and isinstance(manager.store("file").store, FileStore)
    assert isinstance(manager.store("database").store, DatabaseStore) and isinstance(manager.store("redis").store, RedisStore)
    assert manager.store("memory") is manager.store("memory")
    with pytest.raises(KeyError):
        manager.store("nope")
    cfg.set("cache.stores.bad", {"driver": "carrier-pigeon"})
    with pytest.raises(ValueError, match="Unsupported"):
        manager.store("bad")
    await Cache.put("proxied", 1)
    assert await manager.store().get("proxied") == 1
    with pytest.raises(AttributeError):
        manager._private
    await manager.close()


def test_file_store_keys_cannot_touch_the_filesystem(tmp_path):
    store = FileStore(str(tmp_path))
    assert store._path("../../etc/passwd").parent == tmp_path and "/" not in store._path("a/b").name


async def test_json_stores_round_trip_rich_values_as_plain_data(tmp_path):
    store = FileStore(str(tmp_path))
    await store.put("d", {"when": dt.datetime(2024, 1, 2, 3, 4, 5), "ids": {1, 2}}, None)
    assert await store.get("d") == {"when": "2024-01-02T03:04:05", "ids": [1, 2]}              # JSON, never pickle
    assert await store.get("absent") is MISSING and await store.ttl("absent") is None
    (tmp_path / store._path("corrupt").name).write_text("{not json")
    assert await store.get("corrupt") is MISSING


async def test_store_ttl_reporting(repo):
    await repo.put("t", 1, 100)
    await repo.forever("forever", 1)
    remaining = await repo.store.ttl(repo._k("t"))
    assert remaining is not None and 90 < remaining <= 100
    assert await repo.store.ttl(repo._k("forever")) is None and await repo.store.ttl(repo._k("missing")) is None


# ---- rate limiting across processes ------------------------------------------------------------------------------------------------
async def test_rate_limits_are_shared_through_the_cache_store(app, client):
    """Two limiter instances (two 'processes') over one Redis store share counters."""
    from kitsune.http.middleware import RateLimiter

    app.make("config").set("cache.stores.redis.port", 56379)
    app.make("config").set("cache.stores.redis.prefix", f"rl{secrets.token_hex(3)}:")
    app.make("config").set("cache.limiter", "redis")
    a, b = RateLimiter(app), RateLimiter(app)
    await a.clear("shared")
    assert await a.hit("shared", 60) == 1 and await b.hit("shared", 60) == 2 and await a.attempts("shared") == 2
    assert await b.too_many_attempts("shared", 2) and not await b.too_many_attempts("shared", 3)
    assert 0 < await b.available_in("shared") <= 60
    await a.clear("shared")
    assert await b.attempts("shared") == 0 and await b.available_in("shared") == 0
    await app.make("cache").close()
