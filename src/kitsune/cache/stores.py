"""Cache stores. Values are serialised as JSON (never pickle) except in the in-process memory store.

Every store implements the same small, *atomic-where-it-matters* interface; everything else (tags, locks, ``remember``,
rate limiting) is built on top of it in :mod:`kitsune.cache.repository`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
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

    async def get(self, key: str) -> Any:             # pragma: no cover - interface
        raise NotImplementedError

    async def put(self, key: str, value: Any, ttl: int | None) -> None:  # pragma: no cover
        raise NotImplementedError

    async def add(self, key: str, value: Any, ttl: int | None) -> bool:  # pragma: no cover
        raise NotImplementedError

    async def increment(self, key: str, amount: int, ttl: int | None) -> int:  # pragma: no cover
        raise NotImplementedError

    async def forget(self, key: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    async def flush(self) -> None:  # pragma: no cover
        raise NotImplementedError

    async def ttl(self, key: str) -> float | None:    # pragma: no cover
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
