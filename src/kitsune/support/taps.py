"""Observation points: framework subsystems announce what they do (a cache hit, a query, a log line...) to whoever registered; recording tools such as Telescope and Pulse listen.

A tap can never break the code it observes: exceptions raised by a callback are swallowed.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable


class Taps:
    def __init__(self) -> None:
        self._callbacks: list[Callable[..., Any]] = []

    def add(self, callback: Callable[..., Any]) -> Callable[..., Any]:
        self._callbacks.append(callback)
        return callback

    def remove(self, callback: Callable[..., Any]) -> None:
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def clear(self) -> None:
        self._callbacks.clear()

    def __bool__(self) -> bool:
        return bool(self._callbacks)

    async def emit(self, *args: Any) -> None:
        for callback in list(self._callbacks):
            try:
                result = callback(*args)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                pass

    def emit_sync(self, *args: Any) -> None:
        """From synchronous code: coroutine callbacks are scheduled on the running loop (and dropped when there is none)."""
        for callback in list(self._callbacks):
            try:
                result = callback(*args)
                if inspect.iscoroutine(result):
                    try:
                        asyncio.get_running_loop().create_task(result)
                    except RuntimeError:
                        result.close()
            except Exception:
                pass
