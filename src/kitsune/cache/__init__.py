from __future__ import annotations

from typing import Any

from kitsune.cache.repository import Lock, LockTimeoutException, Repository, TaggedRepository
from kitsune.cache.stores import MISSING, DatabaseStore, FileStore, MemoryStore, RedisStore, Store
from kitsune.foundation.provider import ServiceProvider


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
            self._stores[name] = Repository(self._build(scfg), cfg.get("prefix", ""))
        return self._stores[name]

    def _build(self, cfg: dict[str, Any]) -> Store:
        driver = cfg.get("driver")
        if driver == "memory":
            return MemoryStore()
        if driver == "file":
            return FileStore(self.app.resolve_path(cfg.get("path", "storage/framework/cache")))
        if driver == "database":
            return DatabaseStore(self.app.make("db"), cfg.get("table", "cache"), cfg.get("connection"))
        if driver == "redis":
            return RedisStore(**{k: v for k, v in cfg.items() if k in ("host", "port", "db", "password", "prefix")})
        if driver == "memcached":
            from kitsune.cache.stores import MemcachedStore

            return MemcachedStore(cfg.get("host", "127.0.0.1"), int(cfg.get("port", 11211)), float(cfg.get("timeout", 5)))
        if driver == "dynamodb":
            from kitsune.cache.stores import DynamoDbStore

            return DynamoDbStore(cfg)
        raise ValueError(f"Unsupported cache driver [{driver}].")

    async def close(self) -> None:
        for repo in self._stores.values():
            if hasattr(repo.store, "close"):
                await repo.store.close()

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)
        return getattr(self.store(), item)


class CacheServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("cache", lambda c: CacheManager(c))
        self.app.alias("cache", CacheManager)

    async def shutdown(self) -> None:
        await self.app.make("cache").close()


__all__ = [
    "CacheManager", "CacheServiceProvider", "DatabaseStore", "FileStore", "Lock", "LockTimeoutException", "MISSING",
    "MemoryStore", "RedisStore", "Repository", "Store", "TaggedRepository",
]
