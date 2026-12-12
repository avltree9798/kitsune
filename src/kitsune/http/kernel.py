"""The HTTP kernel: global middleware → router → response."""

from __future__ import annotations

from typing import Any

from kitsune.http.context import reset_current_request, set_current_request
from kitsune.http.pipeline import Pipeline
from kitsune.http.response import Response


class Kernel:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, destination: Any = None) -> Response:
        from kitsune.support.context import Context

        token = set_current_request(request)
        context_scope = Context.scope()
        context_scope.__enter__()
        try:
            registry = self.app.make("middleware.registry")
            handler = self.app.make("exception.handler")
            pipes = registry.resolve(registry.global_middleware)
            router = self.app.make("router")
            pipeline = Pipeline(on_exception=handler.render_exception)
            return await pipeline.send(request).through(pipes).then(destination or router.dispatch)
        finally:
            context_scope.__exit__(None, None, None)
            reset_current_request(token)

    async def handle_websocket(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        """A websocket handshake runs the same middleware as HTTP (sessions, auth, throttling); rejection closes before ``accept``."""
        from kitsune.http.request import Request
        from kitsune.http.websocket import WebSocket, WebSocketDisconnect

        http_scope = {**scope, "type": "http", "method": "GET", "scheme": "https" if scope.get("scheme") == "wss" else "http"}
        request = Request(http_scope)
        ws = WebSocket(request, scope, receive, send)
        request.state.websocket = ws
        handler = self.app.make("exception.handler")
        try:
            response = await self.handle(request, self.app.make("router").dispatch_websocket)
        except WebSocketDisconnect:
            response = Response(b"", 101)
        except Exception as exc:
            response = await handler.render_exception(request, exc)
        if ws.state == "connecting":                                         # the handler never accepted: the handshake is refused
            await ws.close(1008 if response.status_code < 500 else 1011)
        elif ws.state == "connected":
            await ws.close(1011 if response.status_code >= 500 else 1000)
        await self.terminate(request, response)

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
