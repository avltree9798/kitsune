"""Middleware pipeline: onion-style, async, with per-layer exception conversion."""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable

Next = Callable[[Any], Awaitable[Any]]
Pipe = Callable[[Any, Next], Any]


class Pipeline:
    """``Pipeline().send(request).through([...]).then(destination)``.

    Each pipe is ``async def(request, next) -> response``. If ``on_exception`` is set, an
    exception raised inside a layer is turned into a response *at that layer's boundary*, so
    outer middleware (session saving, CORS...) still gets to decorate error responses.
    """

    def __init__(self, on_exception: Callable[[Any, Exception], Awaitable[Any]] | None = None) -> None:
        self._passable: Any = None
        self._pipes: list[Pipe] = []
        self._on_exception = on_exception

    def send(self, passable: Any) -> "Pipeline":
        self._passable = passable
        return self

    def through(self, pipes: list[Pipe]) -> "Pipeline":
        self._pipes = list(pipes)
        return self

    async def then(self, destination: Callable[[Any], Any]) -> Any:
        async def run_destination(request: Any) -> Any:
            try:
                result = destination(request)
                return await result if inspect.isawaitable(result) else result
            except Exception as exc:
                if self._on_exception is None:
                    raise
                return await self._on_exception(request, exc)

        nxt: Next = run_destination
        for pipe in reversed(self._pipes):
            nxt = self._layer(pipe, nxt)
        return await nxt(self._passable)

    def _layer(self, pipe: Pipe, nxt: Next) -> Next:
        async def layer(request: Any) -> Any:
            try:
                result = pipe(request, nxt)
                return await result if inspect.isawaitable(result) else result
            except Exception as exc:
                if self._on_exception is None:
                    raise
                return await self._on_exception(request, exc)

        return layer
