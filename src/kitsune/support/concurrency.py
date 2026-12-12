"""``Concurrency``: run several callables at once (coroutines natively, blocking functions in worker threads)."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable


async def _run_one(task: Callable[[], Any]) -> Any:
    if inspect.iscoroutinefunction(task):
        return await task()
    result = await asyncio.to_thread(task)
    return await result if inspect.isawaitable(result) else result


class ConcurrencyManager:
    async def run(self, tasks: list[Callable[[], Any]] | dict[str, Callable[[], Any]]) -> list[Any] | dict[str, Any]:
        """``await Concurrency.run([a, b])`` -> ``[ra, rb]``; a dict returns a dict. The first exception propagates."""
        if isinstance(tasks, dict):
            results = await asyncio.gather(*[_run_one(t) for t in tasks.values()])
            return dict(zip(tasks.keys(), results))
        return list(await asyncio.gather(*[_run_one(t) for t in tasks]))

    async def map(self, items: list[Any], fn: Callable[[Any], Any], limit: int = 10) -> list[Any]:
        """Apply ``fn`` to every item with at most ``limit`` running at once; results keep the input order."""
        gate = asyncio.Semaphore(limit)

        async def one(item: Any) -> Any:
            async with gate:
                return await _run_one(lambda: fn(item)) if not inspect.iscoroutinefunction(fn) else await fn(item)

        return list(await asyncio.gather(*[one(i) for i in items]))

    def defer(self, tasks: list[Callable[[], Any]]) -> None:
        """Run the tasks after the response has been sent."""
        from kitsune.http.context import defer

        defer(lambda: self.run(tasks))
