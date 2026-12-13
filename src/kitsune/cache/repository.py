"""``Cache``: the Laravel-style API (remember, tags, locks, ...) over any :class:`~kitsune.cache.stores.Store`."""

from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import math
import secrets
import time
from typing import Any, Callable

from kitsune.cache.stores import MISSING, Store
from kitsune.support.taps import Taps


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


def seconds(ttl: Any) -> int | None:
    """Normalise a TTL (seconds, ``timedelta`` or a deadline ``datetime``) to whole seconds, rounding *up* so that a deadline
    one second away is not truncated to zero. ``None`` means forever; a result of 0 or less means "already expired"."""
    if ttl is None:
        return None
    if isinstance(ttl, _dt.timedelta):
        return math.ceil(ttl.total_seconds())
    if isinstance(ttl, _dt.datetime):
        return math.ceil((ttl - _dt.datetime.now()).total_seconds())
    return int(ttl)


class LockTimeoutException(Exception):
    pass


class Lock:
    """An atomic lock backed by the store's ``add``. ``async with cache.lock("job", 10): ...``"""

    def __init__(self, repo: "Repository", name: str, ttl: int, owner: str | None = None) -> None:
        self.repo, self.name, self.ttl = repo, f"lock:{name}", ttl
        self.owner = owner or secrets.token_hex(8)

    async def acquire(self) -> bool:
        return await self.repo.store.add(self.repo._k(self.name), self.owner, self.ttl)

    async def get(self, callback: Callable[[], Any] | None = None) -> Any:
        if not await self.acquire():
            return False
        if callback is None:
            return True
        try:
            return await _maybe(callback())
        finally:
            await self.release()

    async def block(self, wait: float, callback: Callable[[], Any] | None = None) -> Any:
        deadline = time.monotonic() + wait
        while not await self.acquire():
            if time.monotonic() >= deadline:
                raise LockTimeoutException(f"Could not acquire lock [{self.name}] within {wait}s.")
            await asyncio.sleep(0.05)
        if callback is None:
            return True
        try:
            return await _maybe(callback())
        finally:
            await self.release()

    async def release(self) -> bool:
        """Release only if this instance still owns the lock (it may have expired and been taken by someone else)."""
        if await self.repo.store.get(self.repo._k(self.name)) == self.owner:
            return await self.repo.store.forget(self.repo._k(self.name))
        return False

    async def force_release(self) -> None:
        await self.repo.store.forget(self.repo._k(self.name))

    async def is_owned_by_current_process(self) -> bool:
        return await self.repo.store.get(self.repo._k(self.name)) == self.owner

    async def __aenter__(self) -> "Lock":
        if not await self.acquire():
            raise LockTimeoutException(f"Lock [{self.name}] is already held.")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.release()


class Repository:
    taps = Taps()                       # ("hit" | "missed" | "written" | "forgotten", key): what recording tools such as Telescope listen to

    def __init__(self, store: Store, prefix: str = "") -> None:
        self.store = store
        self.prefix = prefix

    def _k(self, key: str) -> str:
        return f"{self.prefix}:{key}" if self.prefix else key

    # -- reading -------------------------------------------------------------------------------------------------------
    async def get(self, key: str, default: Any = None) -> Any:
        value = await self.store.get(self._k(key))
        if value is MISSING:
            if self.taps:
                await self.taps.emit("missed", key, None)
            return await _maybe(default() if callable(default) else default)
        if self.taps:
            await self.taps.emit("hit", key, value)
        return value

    async def get_many(self, keys: list[str]) -> dict[str, Any]:
        return {k: await self.get(k) for k in keys}

    async def has(self, key: str) -> bool:
        return await self.store.get(self._k(key)) is not MISSING

    async def missing(self, key: str) -> bool:
        return not await self.has(key)

    async def pull(self, key: str, default: Any = None) -> Any:
        value = await self.get(key, default)
        await self.forget(key)
        return value

    # -- writing -------------------------------------------------------------------------------------------------------
    async def put(self, key: str, value: Any, ttl: Any = None) -> None:
        ttl_s = seconds(ttl)
        if ttl_s is not None and ttl_s <= 0:                    # already expired: storing it would be a lie
            await self.store.forget(self._k(key))
            return
        await self.store.put(self._k(key), value, ttl_s)
        if self.taps:
            await self.taps.emit("written", key, value)

    async def put_many(self, values: dict[str, Any], ttl: Any = None) -> None:
        for k, v in values.items():
            await self.put(k, v, ttl)

    async def add(self, key: str, value: Any, ttl: Any = None) -> bool:
        ttl_s = seconds(ttl)
        if ttl_s is not None and ttl_s <= 0:
            return False
        return await self.store.add(self._k(key), value, ttl_s)

    async def forever(self, key: str, value: Any) -> None:
        await self.store.put(self._k(key), value, None)
        if self.taps:
            await self.taps.emit("written", key, value)

    async def forget(self, key: str) -> bool:
        removed = await self.store.forget(self._k(key))
        if self.taps:
            await self.taps.emit("forgotten", key, None)
        return removed

    delete = forget

    async def increment(self, key: str, amount: int = 1, ttl: Any = None) -> int:
        return await self.store.increment(self._k(key), amount, seconds(ttl))

    async def decrement(self, key: str, amount: int = 1, ttl: Any = None) -> int:
        return await self.increment(key, -amount, ttl)

    async def flush(self) -> None:
        await self.store.flush()

    # -- computed values -----------------------------------------------------------------------------------------------
    async def remember(self, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        value = await self.store.get(self._k(key))
        if value is not MISSING:
            return value
        value = await _maybe(callback())
        await self.put(key, value, ttl)
        return value

    async def remember_forever(self, key: str, callback: Callable[[], Any]) -> Any:
        return await self.remember(key, None, callback)

    sear = remember_forever

    async def flexible(self, key: str, ttl: tuple[Any, Any], callback: Callable[[], Any]) -> Any:
        """Stale-while-revalidate: fresh for ``ttl[0]`` seconds, then served stale for up to ``ttl[1]`` while one caller refreshes."""
        fresh, stale = seconds(ttl[0]) or 0, seconds(ttl[1]) or 0
        entry = await self.store.get(self._k(key))
        now = time.time()
        if entry is not MISSING and entry["fresh_until"] > now:
            return entry["value"]
        if entry is not MISSING and await self.lock(f"refresh:{key}", 30).acquire():
            value = await _maybe(callback())
            await self.store.put(self._k(key), {"value": value, "fresh_until": now + fresh}, fresh + stale)
            return value
        if entry is not MISSING:
            return entry["value"]
        value = await _maybe(callback())
        await self.store.put(self._k(key), {"value": value, "fresh_until": now + fresh}, fresh + stale)
        return value

    # -- locks & tags ----------------------------------------------------------------------------------------------------
    def lock(self, name: str, ttl: int = 0, owner: str | None = None) -> Lock:
        return Lock(self, name, ttl or 86400, owner)

    def tags(self, *names: str | list[str]) -> "TaggedRepository":
        flat = [n for item in names for n in ([item] if isinstance(item, str) else item)]
        return TaggedRepository(self, flat)


class TaggedRepository(Repository):
    """Keys live in a namespace derived from each tag's current id; ``flush()`` rotates the ids, orphaning every tagged key."""

    def __init__(self, parent: Repository, tag_names: list[str]) -> None:
        super().__init__(parent.store, parent.prefix)
        self.parent, self.tag_names = parent, tag_names
        self._ns: str | None = None

    async def _namespace(self) -> str:
        ids = []
        for name in self.tag_names:
            key = self.parent._k(f"tag:{name}:id")
            tid = await self.store.get(key)
            if tid is MISSING:
                candidate = secrets.token_hex(8)
                await self.store.add(key, candidate, None)
                tid = await self.store.get(key)
            ids.append(tid)
        return "|".join(ids)

    async def _scoped(self, key: str) -> str:
        return f"tagged:{await self._namespace()}:{key}"

    # every public operation resolves the namespaced key first
    async def get(self, key: str, default: Any = None) -> Any:
        return await self.parent.get(await self._scoped(key), default)

    async def has(self, key: str) -> bool:
        return await self.parent.has(await self._scoped(key))

    async def put(self, key: str, value: Any, ttl: Any = None) -> None:
        await self.parent.put(await self._scoped(key), value, ttl)

    async def add(self, key: str, value: Any, ttl: Any = None) -> bool:
        return await self.parent.add(await self._scoped(key), value, ttl)

    async def forever(self, key: str, value: Any) -> None:
        await self.parent.forever(await self._scoped(key), value)

    async def forget(self, key: str) -> bool:
        return await self.parent.forget(await self._scoped(key))

    delete = forget

    async def increment(self, key: str, amount: int = 1, ttl: Any = None) -> int:
        return await self.parent.increment(await self._scoped(key), amount, ttl)

    async def remember(self, key: str, ttl: Any, callback: Callable[[], Any]) -> Any:
        return await self.parent.remember(await self._scoped(key), ttl, callback)

    async def flush(self) -> None:
        for name in self.tag_names:
            await self.store.put(self.parent._k(f"tag:{name}:id"), secrets.token_hex(8), None)
