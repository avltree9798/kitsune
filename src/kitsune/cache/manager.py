"""Cache repository & manager (Laravel's ``Cache``), backed by Pyloquent's stores."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from pyloquent.cache import FileStore, MemoryStore


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


class Repository:
    def __init__(self, store: Any, prefix: str = "") -> None:
        self.store = store
        self.prefix = prefix

    def _k(self, key: str) -> str:
        return f"{self.prefix}:{key}" if self.prefix else key

    @staticmethod
    def _seconds(ttl: Any) -> int | None:
        if ttl is None:
            return None
        if hasattr(ttl, "total_seconds"):
            return int(ttl.total_seconds())
        return int(ttl)

    async def get(self, key: str, default: Any = None) -> Any:
        if not await self.store.has(self._k(key)):
            return await _maybe(default() if callable(default) else default)
        return await self.store.get(self._k(key))

    async def has(self, key: str) -> bool:
        return await self.store.has(self._k(key))

    async def missing(self, key: str) -> bool:
        return not await self.has(key)

    async def put(self, key: str, value: Any, ttl: Any = None) -> None:
        await self.store.put(self._k(key), value, self._seconds(ttl))

    async def add(self, key: str, value: Any, ttl: Any = None) -> bool:
        if await self.has(key):
            return False
        await self.put(key, value, ttl)
        return True

    async def forever(self, key: str, value: Any) -> None:
        await self.store.put(self._k(key), value, None)

    async def forget(self, key: str) -> bool:
        return await self.store.forget(self._k(key))

    delete = forget

    async def pull(self, key: str, default: Any = None) -> Any:
        value = await self.get(key, default)
        await self.forget(key)
        return value

    async def remember(self, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        if await self.has(key):
            return await self.store.get(self._k(key))
        value = await _maybe(callback())
        await self.put(key, value, ttl)
        return value

    async def remember_forever(self, key: str, callback: Callable[[], Any]) -> Any:
        return await self.remember(key, None, callback)

    async def increment(self, key: str, amount: int = 1) -> int:
        value = int(await self.get(key, 0)) + amount
        # preserve nothing about TTL: counters are typically re-put by their owners
        await self.store.put(self._k(key), value, None)
        return value

    async def decrement(self, key: str, amount: int = 1) -> int:
        return await self.increment(key, -amount)

    async def flush(self) -> None:
        await self.store.flush()


class CacheManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._stores: dict[str, Repository] = {}

    def store(self, name: str | None = None) -> Repository:
        cfg = self.app.make("config").get("cache", {})
        name = name or cfg.get("default", "memory")
        if name not in self._stores:
            scfg = cfg.get("stores", {}).get(name)
            if scfg is None:
                raise KeyError(f"Cache store [{name}] is not defined.")
            driver = scfg.get("driver")
            if driver == "memory":
                store: Any = MemoryStore()
            elif driver == "file":
                store = FileStore(self.app.resolve_path(scfg.get("path", "storage/framework/cache")))
            elif driver == "redis":
                from pyloquent.cache import RedisStore

                store = RedisStore(**{k: v for k, v in scfg.items() if k != "driver"})
            else:
                raise ValueError(f"Unsupported cache driver [{driver}].")
            self._stores[name] = Repository(store, cfg.get("prefix", ""))
        return self._stores[name]

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)
        return getattr(self.store(), item)
