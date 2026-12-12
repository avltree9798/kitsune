"""The HTTP kernel: global middleware → router → response."""

from __future__ import annotations

from typing import Any

from kitsune.http.context import reset_current_request, set_current_request
from kitsune.http.pipeline import Pipeline
from kitsune.http.response import Response


class Kernel:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any) -> Response:
        token = set_current_request(request)
        try:
            registry = self.app.make("middleware.registry")
            handler = self.app.make("exception.handler")
            pipes = registry.resolve(registry.global_middleware)
            router = self.app.make("router")
            pipeline = Pipeline(on_exception=handler.render_exception)
            return await pipeline.send(request).through(pipes).then(router.dispatch)
        finally:
            reset_current_request(token)

    async def terminate(self, request: Any, response: Response) -> None:
        """After the response is sent: ``terminate()`` on terminable middleware, then deferred callbacks. Errors are logged, never raised."""
        import inspect

        calls = [m.terminate for m in getattr(request.state, "terminable", [])]
        deferred = list(getattr(request.state, "deferred", []))
        for call in calls:
            await self._safely(lambda c=call: c(request, response))
        for cb in deferred:
            await self._safely(cb)

    async def _safely(self, call: Any) -> None:
        import inspect

        try:
            result = call()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            try:
                self.app.make("log").error(f"Error after the response was sent: {exc}", exc_info=exc)
            except Exception:
                pass
