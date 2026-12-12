"""Cache stores. Values are serialised as JSON (never pickle) except in the in-process memory store.

Every store implements the same small, *atomic-where-it-matters* interface; everything else (tags, locks, ``remember``,
rate limiting) is built on top of it in :mod:`kitsune.cache.repository`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import secrets
import time
from pathlib import Path
from typing import Any

from kitsune.http.response import json_default

MISSING = object()


def dumps(value: Any) -> str:
    return json.dumps(value, default=json_default, separators=(",", ":"))


class Store:
    """Interface. ``ttl`` is in seconds (``None`` = forever)."""

    async def get(self, key: str) -> Any:
        raise NotImplementedError

    async def put(self, key: str, value: Any, ttl: int | None) -> None:
        raise NotImplementedError

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:
        raise NotImplementedError

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:
        raise NotImplementedError

    async def forget(self, key: str) -> bool:
        raise NotImplementedError

    async def flush(self) -> None:
        raise NotImplementedError

    async def ttl(self, key: str) -> float | None:
        raise NotImplementedError


def _expiry(ttl: int | None) -> float | None:
    return None if ttl is None else time.time() + ttl


# ---------------------------------------------------------------------------------------------------------------------
class MemoryStore(Store):
    """In-process; stores Python objects as they are. A single event loop makes each operation atomic."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[Any, float | None]] = {}

    def _live(self, key: str) -> tuple[Any, float | None] | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        if entry[1] is not None and entry[1] <= time.time():
            del self._data[key]
            return None
        return entry

    async def get(self, key: str) -> Any:
        entry = self._live(key)
        return MISSING if entry is None else entry[0]

    async def put(self, key: str, value: Any, ttl: int | None) -> None:
        self._data[key] = (value, _expiry(ttl))

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:
        if self._live(key) is not None:
            return False
        self._data[key] = (value, _expiry(ttl))
        return True

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:
        entry = self._live(key)
        current = int(entry[0]) if entry is not None else 0
        expires = entry[1] if entry is not None else _expiry(ttl)       # the window starts at the first hit
        self._data[key] = (current + amount, expires)
        return current + amount

    async def forget(self, key: str) -> bool:
        return self._data.pop(key, None) is not None

    async def flush(self) -> None:
        self._data.clear()

    async def ttl(self, key: str) -> float | None:
        entry = self._live(key)
        return None if entry is None or entry[1] is None else max(0.0, entry[1] - time.time())


# ---------------------------------------------------------------------------------------------------------------------
class FileStore(Store):
    """One JSON file per key (named by hash, so keys can never touch the filesystem path)."""

    def __init__(self, directory: str) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

    def _path(self, key: str) -> Path:
        return self.dir / (hashlib.sha256(key.encode()).hexdigest() + ".cache")

    def _read(self, key: str) -> dict[str, Any] | None:
        p = self._path(key)
        try:
            entry = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if entry.get("exp") is not None and entry["exp"] <= time.time():
            p.unlink(missing_ok=True)
            return None
        return entry

    def _write(self, key: str, value: Any, exp: float | None) -> None:
        p = self._path(key)
        tmp = p.with_suffix(f".{secrets.token_hex(4)}.tmp")
        tmp.write_text(dumps({"v": value, "exp": exp}), encoding="utf-8")
        os.replace(tmp, p)

    async def get(self, key: str) -> Any:
        entry = self._read(key)
        return MISSING if entry is None else entry["v"]

    async def put(self, key: str, value: Any, ttl: int | None) -> None:
        async with self._lock:
            self._write(key, value, _expiry(ttl))

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:
        async with self._lock:
            if self._read(key) is not None:
                return False
            self._write(key, value, _expiry(ttl))
            return True

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:
        async with self._lock:
            entry = self._read(key)
            current = int(entry["v"]) if entry else 0
            exp = entry["exp"] if entry else _expiry(ttl)
            self._write(key, current + amount, exp)
            return current + amount

    async def forget(self, key: str) -> bool:
        p = self._path(key)
        existed = p.exists()
        p.unlink(missing_ok=True)
        return existed

    async def flush(self) -> None:
        for p in self.dir.glob("*.cache"):
            p.unlink(missing_ok=True)

    async def ttl(self, key: str) -> float | None:
        entry = self._read(key)
        return None if entry is None or entry["exp"] is None else max(0.0, entry["exp"] - time.time())


# ---------------------------------------------------------------------------------------------------------------------
class DatabaseStore(Store):
    """Uses a ``cache`` table (see ``shokunin cache:table``): ``key`` (unique), ``value`` (JSON), ``expiration`` (unix time)."""

    def __init__(self, db: Any, table: str = "cache", connection: str | None = None) -> None:
        self.db, self.table, self.connection = db, table, connection
        self._lock = asyncio.Lock()    # all coroutines share one connection, so serialise read-modify-write sequences

    def _q(self) -> Any:
        return self.db.table(self.table, self.connection)

    def _sql_dialect(self) -> tuple[str, str]:
        """(identifier quote, integer cast type) for the connection's SQL dialect."""
        grammar = type(self.db.connection(self.connection).grammar).__name__
        if grammar == "MySQLGrammar":
            return "`", "SIGNED"
        return '"', "BIGINT" if grammar == "PostgresGrammar" else "INTEGER"

    async def _live(self, key: str) -> dict[str, Any] | None:
        row = await self._q().where("key", key).first()
        if row is None:
            return None
        if row["expiration"] is not None and row["expiration"] <= time.time():
            await self._q().where("key", key).delete()
            return None
        return row

    async def get(self, key: str) -> Any:
        row = await self._live(key)
        return MISSING if row is None else json.loads(row["value"])

    async def put(self, key: str, value: Any, ttl: int | None) -> None:
        async with self._lock:
            await self._q().where("key", key).delete()
            await self._q().insert({"key": key, "value": dumps(value), "expiration": _expiry(ttl)})

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:
        from pyloquent.exceptions import QueryException

        async with self._lock:
            if await self._live(key) is not None:
                return False
            try:
                await self._q().insert({"key": key, "value": dumps(value), "expiration": _expiry(ttl)})
            except QueryException:        # another process won the race: the unique key already exists
                return False
            return True

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:
        """One atomic ``UPDATE ... SET value = value + n`` (safe across processes); the lock only protects our shared connection."""
        async with self._lock:
            if await self._live(key) is None and await self._add_unlocked(key, amount, ttl):
                return amount
            q, cast = self._sql_dialect()
            await self.db.statement(
                f"UPDATE {q}{self.table}{q} SET {q}value{q} = CAST({q}value{q} AS {cast}) + ? WHERE {q}key{q} = ?", [amount, key], self.connection
            )
            row = await self._live(key)
            return int(json.loads(row["value"])) if row else amount

    async def _add_unlocked(self, key: str, value: Any, ttl: int | None) -> bool:
        from pyloquent.exceptions import QueryException

        try:
            await self._q().insert({"key": key, "value": dumps(value), "expiration": _expiry(ttl)})
        except QueryException:
            return False
        return True

    async def forget(self, key: str) -> bool:
        return await self._q().where("key", key).delete() > 0

    async def flush(self) -> None:
        await self._q().delete_all()

    async def ttl(self, key: str) -> float | None:
        row = await self._live(key)
        return None if row is None or row["expiration"] is None else max(0.0, row["expiration"] - time.time())


# ---------------------------------------------------------------------------------------------------------------------
class RedisStore(Store):
    """Redis via ``redis.asyncio``; atomic ``SET NX`` / ``INCRBY``. Values are JSON."""

    _INCR = """
    local v = redis.call('INCRBY', KEYS[1], ARGV[1])
    if tonumber(ARGV[2]) > 0 and redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
    return v
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 6379, db: int = 0, password: str | None = None, prefix: str = "") -> None:
        import redis.asyncio as aioredis

        self.client = aioredis.Redis(host=host, port=port, db=db, password=password, decode_responses=True)
        self.prefix = prefix

    def _k(self, key: str) -> str:
        return f"{self.prefix}{key}"

    async def get(self, key: str) -> Any:
        raw = await self.client.get(self._k(key))
        return MISSING if raw is None else json.loads(raw)

    async def put(self, key: str, value: Any, ttl: int | None) -> None:
        await self.client.set(self._k(key), dumps(value), ex=ttl)

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:
        return bool(await self.client.set(self._k(key), dumps(value), ex=ttl, nx=True))

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:
        return int(await self.client.eval(self._INCR, 1, self._k(key), amount, ttl or 0))

    async def forget(self, key: str) -> bool:
        return bool(await self.client.delete(self._k(key)))

    async def flush(self) -> None:
        keys = [k async for k in self.client.scan_iter(match=f"{self.prefix}*", count=200)]
        if keys:
            await self.client.delete(*keys)

    async def ttl(self, key: str) -> float | None:
        remaining = await self.client.ttl(self._k(key))
        return None if remaining < 0 else float(remaining)

    async def close(self) -> None:
        await self.client.aclose()


# ---------------------------------------------------------------------------------------------------------------------
class MemcachedStore(Store):
    """Memcached over its text protocol (one pooled connection per store). Values are JSON envelopes ``{"v": value, "exp": deadline}``, so ``ttl()``
    works even though memcached cannot report it, and ``increment`` is atomic through ``gets``/``cas``."""

    MAX_KEY = 200

    def __init__(self, host: str = "127.0.0.1", port: int = 11211, timeout: float = 5) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self._reader: Any = None
        self._writer: Any = None
        self._lock = asyncio.Lock()
        self._incr_lock = asyncio.Lock()          # callers in this process queue up; other processes are handled by cas retries

    @staticmethod
    def _key(key: str) -> str:
        if len(key) <= MemcachedStore.MAX_KEY and key.isascii() and not any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in key):
            return key
        return "h:" + hashlib.sha256(key.encode()).hexdigest()

    @staticmethod
    def _exptime(ttl: int | None) -> int:
        if ttl is None:
            return 0
        return max(1, int(ttl)) if ttl <= 60 * 60 * 24 * 30 else int(time.time() + ttl)       # beyond 30 days memcached reads it as an absolute time

    async def _exchange(self, request: bytes, expect_value: bool = False) -> tuple[list[str], bytes]:
        async with self._lock:
            if self._writer is None or self._writer.is_closing():
                self._reader, self._writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
            try:
                self._writer.write(request)
                await self._writer.drain()
                line = (await asyncio.wait_for(self._reader.readline(), self.timeout)).decode().rstrip("\r\n")
                if expect_value and line.startswith("VALUE"):
                    header = line.split(" ")
                    data = (await asyncio.wait_for(self._reader.readexactly(int(header[3]) + 2), self.timeout))[:-2]
                    await asyncio.wait_for(self._reader.readline(), self.timeout)               # END
                    return header, data
                return line.split(" "), b""
            except Exception:
                self._writer.close()
                raise

    async def _raw_fetch(self, key: str, with_cas: bool = False) -> tuple[dict[str, Any], str | None] | None:
        header, data = await self._exchange(f"{'gets' if with_cas else 'get'} {self._key(key)}\r\n".encode(), True)
        if header[0] != "VALUE":
            return None
        return json.loads(data), (header[4] if with_cas and len(header) > 4 else None)

    async def _fetch(self, key: str, with_cas: bool = False) -> tuple[dict[str, Any], str | None] | None:
        found = await self._raw_fetch(key, with_cas)
        if found is None or (found[0].get("exp") is not None and found[0]["exp"] <= time.time()):       # our own deadline can be earlier than memcached's whole-second one
            return None
        return found

    async def _store(self, command: str, key: str, value: Any, ttl: int | None, cas: str | None = None) -> str:
        data = dumps({"v": value, "exp": _expiry(ttl)}).encode()
        line = f"{command} {self._key(key)} 0 {self._exptime(ttl)} {len(data)}{' ' + cas if cas else ''}\r\n".encode()
        status, _ = await self._exchange(line + data + b"\r\n")
        if status[0] not in ("STORED", "NOT_STORED", "EXISTS", "NOT_FOUND"):
            raise RuntimeError(f"Memcached answered {' '.join(status)}")
        return status[0]

    async def get(self, key: str) -> Any:
        found = await self._fetch(key)
        return MISSING if found is None else found[0]["v"]

    async def put(self, key: str, value: Any, ttl: int | None) -> None:
        await self._store("set", key, value, ttl)

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:
        if await self._store("add", key, value, ttl) == "STORED":
            return True
        found = await self._raw_fetch(key, with_cas=True)
        if found is None:                                                                         # it vanished between the two requests: try once more
            return await self._store("add", key, value, ttl) == "STORED"
        entry, cas = found
        if entry.get("exp") is None or entry["exp"] > time.time():
            return False
        return await self._store("cas", key, value, ttl, cas) == "STORED"                          # expired but not yet evicted: replace it, atomically

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:
        async with self._incr_lock:
            for _ in range(50):
                found = await self._fetch(key, with_cas=True)
                if found is None:
                    if await self._store("add", key, amount, ttl) == "STORED":
                        return amount
                    continue
                entry, cas = found
                new = int(entry["v"]) + amount
                remaining = None if entry.get("exp") is None else max(1, int(entry["exp"] - time.time()))
                data = dumps({"v": new, "exp": entry.get("exp")}).encode()
                status, _ = await self._exchange(f"cas {self._key(key)} 0 {self._exptime(remaining)} {len(data)} {cas}\r\n".encode() + data + b"\r\n")
                if status[0] == "STORED":
                    return new
        raise RuntimeError(f"Could not increment [{key}]: too much contention.")

    async def forget(self, key: str) -> bool:
        status, _ = await self._exchange(f"delete {self._key(key)}\r\n".encode())
        return status[0] == "DELETED"

    async def flush(self) -> None:
        await self._exchange(b"flush_all\r\n")

    async def ttl(self, key: str) -> float | None:
        found = await self._fetch(key)
        return None if found is None or found[0].get("exp") is None else max(0.0, found[0]["exp"] - time.time())

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None


class DynamoDbStore(Store):
    """Amazon DynamoDB: a table with a string partition key (default ``key``). ``put``/``add``/``increment`` are single conditional requests, so they are atomic
    across processes; integers are stored as numbers so ``increment`` is one ``ADD`` update. Expiry is enforced on read to the millisecond (``<expiration>_ms``);
    enable DynamoDB TTL on the ``expires_at`` attribute (whole seconds) to let AWS reclaim space."""

    def __init__(self, config: dict[str, Any]) -> None:
        from kitsune.support.aws import AwsClient

        self.aws = AwsClient(config, "dynamodb")
        self.table = config.get("table", "cache")
        attrs = config.get("attributes", {})
        self.key_attr, self.value_attr, self.expires_attr = attrs.get("key", "key"), attrs.get("value", "value"), attrs.get("expiration", "expires_at")
        self.precise_attr = self.expires_attr + "_ms"

    async def _call(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        url = self.aws.host_url(f"dynamodb.{self.aws.region}.amazonaws.com") + "/"
        response = await self.aws.request("POST", url, headers={"Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": f"DynamoDB_20120810.{action}"},
                                          body=json.dumps(body).encode(), expected=(200,))
        return response.json()

    def _encode(self, value: Any) -> dict[str, str]:
        return {"N": str(value)} if isinstance(value, int) and not isinstance(value, bool) else {"S": dumps(value)}

    @staticmethod
    def _decode(attribute: dict[str, str]) -> Any:
        return int(attribute["N"]) if "N" in attribute else json.loads(attribute["S"])

    def _item(self, key: str, value: Any, ttl: int | None) -> dict[str, Any]:
        item: dict[str, Any] = {self.key_attr: {"S": key}, self.value_attr: self._encode(value)}
        if ttl is not None:
            deadline = time.time() + ttl
            item[self.expires_attr] = {"N": str(math.ceil(deadline))}
            item[self.precise_attr] = {"N": str(int(deadline * 1000))}
        return item

    def _live(self, item: dict[str, Any]) -> bool:
        return self.precise_attr not in item or int(item[self.precise_attr]["N"]) > time.time() * 1000

    async def _fetch(self, key: str) -> dict[str, Any] | None:
        item = (await self._call("GetItem", {"TableName": self.table, "Key": {self.key_attr: {"S": key}}, "ConsistentRead": True})).get("Item")
        return item if item and self._live(item) else None

    async def get(self, key: str) -> Any:
        item = await self._fetch(key)
        return MISSING if item is None else self._decode(item[self.value_attr])

    async def put(self, key: str, value: Any, ttl: int | None) -> None:
        await self._call("PutItem", {"TableName": self.table, "Item": self._item(key, value, ttl)})

    _LIVE_CONDITION = "attribute_exists(#k) AND (attribute_not_exists(#p) OR #p > :now)"

    def _names(self) -> dict[str, str]:
        return {"#k": self.key_attr, "#p": self.precise_attr, "#v": self.value_attr}

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:
        from kitsune.support.aws import AwsError

        try:
            await self._call("PutItem", {"TableName": self.table, "Item": self._item(key, value, ttl), "ConditionExpression": "attribute_not_exists(#k) OR #p <= :now",
                                         "ExpressionAttributeNames": {"#k": self.key_attr, "#p": self.precise_attr},
                                         "ExpressionAttributeValues": {":now": {"N": str(int(time.time() * 1000))}}})
        except AwsError as exc:
            if exc.code == "ConditionalCheckFailedException":
                return False
            raise
        return True

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:
        from kitsune.support.aws import AwsError

        for _ in range(5):
            try:
                updated = await self._call("UpdateItem", {"TableName": self.table, "Key": {self.key_attr: {"S": key}}, "UpdateExpression": "ADD #v :amount",
                                                          "ConditionExpression": self._LIVE_CONDITION, "ExpressionAttributeNames": self._names(),
                                                          "ExpressionAttributeValues": {":amount": {"N": str(amount)}, ":now": {"N": str(int(time.time() * 1000))}},
                                                          "ReturnValues": "UPDATED_NEW"})
                return int(updated["Attributes"][self.value_attr]["N"])
            except AwsError as exc:
                if exc.code != "ConditionalCheckFailedException":
                    raise
            if await self.add(key, amount, ttl):                     # missing or expired: start the counter (another caller may beat us to it: then retry the ADD)
                return amount
        raise RuntimeError(f"Could not increment [{key}]: too much contention.")

    async def forget(self, key: str) -> bool:
        old = await self._call("DeleteItem", {"TableName": self.table, "Key": {self.key_attr: {"S": key}}, "ReturnValues": "ALL_OLD"})
        return bool(old.get("Attributes")) and self._live(old["Attributes"])

    async def flush(self) -> None:
        start: dict[str, Any] | None = None
        while True:
            page = await self._call("Scan", {"TableName": self.table, "ProjectionExpression": "#k", "ExpressionAttributeNames": {"#k": self.key_attr}, "Limit": 100,
                                             **({"ExclusiveStartKey": start} if start else {})})
            items = page.get("Items", [])
            for i in range(0, len(items), 25):
                await self._call("BatchWriteItem", {"RequestItems": {self.table: [{"DeleteRequest": {"Key": item}} for item in items[i:i + 25]]}})
            start = page.get("LastEvaluatedKey")
            if not start:
                return

    async def ttl(self, key: str) -> float | None:
        item = await self._fetch(key)
        if item is None or self.precise_attr not in item:
            return None
        return max(0.0, int(item[self.precise_attr]["N"]) / 1000 - time.time())
