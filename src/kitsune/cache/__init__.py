from kitsune.cache.manager import CacheManager, Repository
from kitsune.foundation.provider import ServiceProvider


class CacheServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("cache", lambda c: CacheManager(c))
        self.app.alias("cache", CacheManager)


__all__ = ["CacheManager", "CacheServiceProvider", "Repository"]
