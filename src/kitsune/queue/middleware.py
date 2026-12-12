"""Job middleware: ``def middleware(self): return [WithoutOverlapping(self.user.id)]``."""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable

from kitsune.queue.job import Job


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


def _app() -> Any:
    from kitsune.foundation.application import Application

    return Application.get_instance()


class WithoutOverlapping:
    """Only one job with this key runs at a time; others are released back to the queue."""

    def __init__(self, key: str = "", release_after: int = 0, expire_after: int = 3600) -> None:
        self.key, self.release_after, self.expire_after = key, release_after, expire_after

    async def handle(self, job: Job, nxt: Callable[[Job], Awaitable[Any]]) -> Any:
        lock = _app().make("cache").store().lock(f"overlap:{type(job).__name__}:{self.key}", self.expire_after)
        if not await lock.acquire():
            return job.release(self.release_after)
        try:
            return await nxt(job)
        finally:
            await lock.release()


class RateLimited:
    """Uses a named limiter registered with ``RateLimiter.for_``; jobs over the limit are released until the window resets."""

    def __init__(self, limiter: str) -> None:
        self.limiter = limiter

    async def handle(self, job: Job, nxt: Callable[[Job], Awaitable[Any]]) -> Any:
        limiter = _app().make("rate.limiter")
        factory = limiter.limiter(self.limiter)
        if factory is None:
            raise KeyError(f"Rate limiter [{self.limiter}] is not defined.")
        limits = factory(job)
        for i, limit in enumerate(limits if isinstance(limits, list) else [limits]):
            key = f"job:{self.limiter}:{i}:{limit.key}"
            if await limiter.hit(key, limit.decay_seconds) > limit.max_attempts:
                return job.release(await limiter.available_in(key) or 1)
        return await nxt(job)


class Skip:
    """``Skip.when(condition)`` / ``Skip.unless(condition)``: quietly skip the job."""

    def __init__(self, skip: bool) -> None:
        self._skip = skip

    @classmethod
    def when(cls, condition: Any) -> "Skip":
        return cls(bool(_value(condition)))

    @classmethod
    def unless(cls, condition: Any) -> "Skip":
        return cls(not _value(condition))

    async def handle(self, job: Job, nxt: Callable[[Job], Awaitable[Any]]) -> Any:
        return None if self._skip else await nxt(job)


def _value(value: Any) -> Any:
    return value() if callable(value) else value


class ThrottlesExceptions:
    """After ``max_attempts`` exceptions inside ``decay_seconds``, release jobs for ``retry_after`` seconds instead of running them."""

    def __init__(self, max_attempts: int = 10, decay_seconds: int = 600, retry_after: int = 600, key: str = "") -> None:
        self.max_attempts, self.decay, self.retry_after, self.key = max_attempts, decay_seconds, retry_after, key

    async def handle(self, job: Job, nxt: Callable[[Job], Awaitable[Any]]) -> Any:
        cache = _app().make("cache").store()
        key = f"throttle-exceptions:{type(job).__name__}:{self.key}"
        if int(await cache.get(key, 0)) >= self.max_attempts:
            return job.release(self.retry_after)
        try:
            return await nxt(job)
        except Exception:
            await cache.add(f"{key}:window", 1, self.decay)
            await cache.increment(key, 1, self.decay)
            raise
