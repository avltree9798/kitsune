"""The router: registration DSL, groups, resources, matching and dispatch."""

from __future__ import annotations

import inspect
import runpy
from typing import Any, Callable

from kitsune.http.exceptions import MethodNotAllowedHttpException, NotFoundHttpException
from kitsune.http.pipeline import Pipeline
from kitsune.http.request import Request
from kitsune.http.response import Redirect, Response
from kitsune.routing.route import Route
from kitsune.routing.resolver import ActionInvoker
from kitsune.support.str import Str

VERBS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
RESOURCE_ACTIONS = ["index", "create", "store", "show", "edit", "update", "destroy"]
API_ACTIONS = ["index", "store", "show", "update", "destroy"]


class RouteRegistrar:
    """Fluent group builder: ``Route.prefix('api').middleware('auth').group(...)``."""

    def __init__(self, router: "Router") -> None:
        self._router = router
        self._attrs: dict[str, Any] = {}

    def prefix(self, prefix: str) -> "RouteRegistrar":
        self._attrs["prefix"] = prefix
        return self

    def name(self, name: str) -> "RouteRegistrar":
        self._attrs["name"] = name
        return self

    def middleware(self, *middleware: Any) -> "RouteRegistrar":
        flat: list[Any] = []
        for m in middleware:
            flat.extend(m if isinstance(m, (list, tuple)) else [m])
        self._attrs.setdefault("middleware", []).extend(flat)
        return self

    def without_middleware(self, *middleware: Any) -> "RouteRegistrar":
        self._attrs.setdefault("without_middleware", []).extend(middleware)
        return self

    def where(self, name: str | dict[str, str], pattern: str | None = None) -> "RouteRegistrar":
        self._attrs.setdefault("where", {}).update(name if isinstance(name, dict) else {name: pattern})
        return self

    def controller(self, controller: Any) -> "RouteRegistrar":
        self._attrs["controller"] = controller
        return self

    def group(self, routes: Callable[[], Any] | str) -> None:
        self._router.group(self._attrs, routes)

    def __enter__(self) -> "RouteRegistrar":
        self._router._push_group(self._attrs)
        return self

    def __exit__(self, *exc: Any) -> None:
        self._router._pop_group()

    def __getattr__(self, verb: str) -> Any:
        # route registration inside a fluent chain: Route.middleware('auth').get('/x', fn)
        if verb in {v.lower() for v in VERBS} | {"any", "match", "resource", "api_resource", "view", "redirect"}:
            target = getattr(self._router, verb)

            def registered(*a: Any, **kw: Any) -> Any:
                self._router._push_group(self._attrs)
                try:
                    result = target(*a, **kw)
                finally:
                    self._router._pop_group()
                if callable(result) and not isinstance(result, (Route, ResourceRegistration)):
                    # decorator form (``@Route.middleware("web").get("/x")``): the route is registered later,
                    # so the group must be active again at that moment.
                    decorator = result

                    def within_group(fn: Any) -> Any:
                        self._router._push_group(self._attrs)
                        try:
                            return decorator(fn)
                        finally:
                            self._router._pop_group()

                    return within_group
                return result

            return registered
        raise AttributeError(verb)


class ResourceRegistration:
    """Returned by ``resource()`` so the set of routes can be trimmed fluently."""

    def __init__(self, router: "Router", routes: dict[str, Route]) -> None:
        self._router = router
        self.routes = routes

    def only(self, *actions: str) -> "ResourceRegistration":
        keep = {a for x in actions for a in ([x] if isinstance(x, str) else x)}
        for action in list(self.routes):
            if action not in keep:
                self._router._remove(self.routes.pop(action))
        return self

    def except_(self, *actions: str) -> "ResourceRegistration":
        drop = {a for x in actions for a in ([x] if isinstance(x, str) else x)}
        for action in list(self.routes):
            if action in drop:
                self._router._remove(self.routes.pop(action))
        return self

    def middleware(self, *middleware: Any) -> "ResourceRegistration":
        for r in self.routes.values():
            r.middleware(*middleware)
        return self

    def names(self, names: dict[str, str]) -> "ResourceRegistration":
        for action, n in names.items():
            if action in self.routes:
                self.routes[action].name_ = n
        return self


class Router:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.routes: list[Route] = []
        self._group_stack: list[dict[str, Any]] = []
        self._fallback: Route | None = None
        self._invoker = ActionInvoker(app)

    # -- group machinery ------------------------------------------------------------------
    def _push_group(self, attrs: dict[str, Any]) -> None:
        parent = self._group_stack[-1] if self._group_stack else {}
        merged: dict[str, Any] = {
            "prefix": "/".join(p.strip("/") for p in (parent.get("prefix", ""), attrs.get("prefix", "")) if p.strip("/")),
            "name": parent.get("name", "") + attrs.get("name", ""),
            "middleware": list(parent.get("middleware", [])) + list(attrs.get("middleware", [])),
            "without_middleware": list(parent.get("without_middleware", [])) + list(attrs.get("without_middleware", [])),
            "where": {**parent.get("where", {}), **attrs.get("where", {})},
            "controller": attrs.get("controller", parent.get("controller")),
        }
        self._group_stack.append(merged)

    def _pop_group(self) -> None:
        self._group_stack.pop()

    def group(self, attrs: dict[str, Any] | Callable[[], Any] | str, routes: Callable[[], Any] | str | None = None) -> None:
        if routes is None:
            attrs, routes = {}, attrs  # type: ignore[assignment]
        self._push_group(attrs)  # type: ignore[arg-type]
        try:
            if callable(routes):
                routes()
            else:
                runpy.run_path(str(routes))
        finally:
            self._pop_group()

    # fluent entry points -----------------------------------------------------------------------
    def prefix(self, prefix: str) -> RouteRegistrar:
        return RouteRegistrar(self).prefix(prefix)

    def middleware(self, *middleware: Any) -> RouteRegistrar:
        return RouteRegistrar(self).middleware(*middleware)

    def name(self, name: str) -> RouteRegistrar:
        return RouteRegistrar(self).name(name)

    def controller(self, controller: Any) -> RouteRegistrar:
        return RouteRegistrar(self).controller(controller)

    def without_middleware(self, *middleware: Any) -> RouteRegistrar:
        return RouteRegistrar(self).without_middleware(*middleware)

    # -- registration ----------------------------------------------------------------------------
    def add_route(self, methods: list[str], uri: str, action: Any) -> Route:
        group = self._group_stack[-1] if self._group_stack else {}
        full = "/".join(p.strip("/") for p in (group.get("prefix", ""), uri) if p.strip("/"))
        if isinstance(action, str) and group.get("controller") is not None:
            action = (group["controller"], action)
        route = Route(methods, full, action)
        route.name_prefix = group.get("name", "")
        route.middleware_list = list(group.get("middleware", []))
        route.excluded_middleware = list(group.get("without_middleware", []))
        route.wheres = dict(group.get("where", {}))
        self.routes.append(route)
        return route

    def _remove(self, route: Route) -> None:
        if route in self.routes:
            self.routes.remove(route)

    def _verb(self, methods: list[str], uri: str, action: Any = None) -> Any:
        if action is None:  # decorator form: @Route.get('/x')
            def decorator(fn: Any) -> Any:
                self.add_route(methods, uri, fn)
                return fn
            return decorator
        return self.add_route(methods, uri, action)

    def get(self, uri: str, action: Any = None) -> Any:
        return self._verb(["GET"], uri, action)

    def post(self, uri: str, action: Any = None) -> Any:
        return self._verb(["POST"], uri, action)

    def put(self, uri: str, action: Any = None) -> Any:
        return self._verb(["PUT"], uri, action)

    def patch(self, uri: str, action: Any = None) -> Any:
        return self._verb(["PATCH"], uri, action)

    def delete(self, uri: str, action: Any = None) -> Any:
        return self._verb(["DELETE"], uri, action)

    def options(self, uri: str, action: Any = None) -> Any:
        return self._verb(["OPTIONS"], uri, action)

    def any(self, uri: str, action: Any = None) -> Any:
        return self._verb(list(VERBS), uri, action)

    def match(self, methods: list[str], uri: str, action: Any = None) -> Any:
        return self._verb([m.upper() for m in methods], uri, action)

    def websocket(self, uri: str, action: Any = None) -> Any:
        """``Route.websocket("/chat/{room}", handler)``; ``handler(ws: WebSocket, room)``. Decorator form is supported."""
        return self._verb(["WEBSOCKET"], uri, action)

    def redirect(self, uri: str, destination: str, status: int = 302) -> Route:
        return self.add_route(["GET", "HEAD"], uri, lambda: Redirect(destination, status))

    def permanent_redirect(self, uri: str, destination: str) -> Route:
        return self.redirect(uri, destination, 301)

    def view(self, uri: str, view: str, data: dict[str, Any] | None = None, status: int = 200) -> Route:
        from kitsune.view.factory import view as make_view

        return self.add_route(["GET", "HEAD"], uri, lambda: make_view(view, data or {}, status))

    def fallback(self, action: Any) -> Route:
        route = Route(["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], "{__fallback__}", action)
        route.where("__fallback__", ".*")
        group = self._group_stack[-1] if self._group_stack else {}
        route.middleware_list = list(group.get("middleware", []))
        self._fallback = route
        return route

    # -- resources ----------------------------------------------------------------------------------
    def resource(self, name: str, controller: Any, only: list[str] | None = None, except_: list[str] | None = None,
                 parameters: dict[str, str] | None = None, api: bool = False, names: dict[str, str] | None = None) -> ResourceRegistration:
        actions = list(API_ACTIONS if api else RESOURCE_ACTIONS)
        if only is not None:
            actions = [a for a in actions if a in only]
        if except_:
            actions = [a for a in actions if a not in except_]

        segments = name.strip("/").split(".")
        uri = ""
        for seg in segments[:-1]:
            uri += f"{seg}/{{{self._param_name(seg, parameters)}}}/"
        base = uri + segments[-1]
        param = self._param_name(segments[-1], parameters)
        route_name = ".".join(segments)
        defs = {
            "index": (["GET"], base),
            "create": (["GET"], f"{base}/create"),
            "store": (["POST"], base),
            "show": (["GET"], f"{base}/{{{param}}}"),
            "edit": (["GET"], f"{base}/{{{param}}}/edit"),
            "update": (["PUT", "PATCH"], f"{base}/{{{param}}}"),
            "destroy": (["DELETE"], f"{base}/{{{param}}}"),
        }
        made: dict[str, Route] = {}
        for action in actions:
            methods, uri_ = defs[action]
            route = self.add_route(methods, uri_, (controller, action))
            route.name((names or {}).get(action, f"{route_name}.{action}"))
            made[action] = route
        return ResourceRegistration(self, made)

    def api_resource(self, name: str, controller: Any, **kw: Any) -> ResourceRegistration:
        return self.resource(name, controller, api=True, **kw)

    @staticmethod
    def _param_name(segment: str, parameters: dict[str, str] | None) -> str:
        if parameters and segment in parameters:
            return parameters[segment]
        return Str.snake(Str.singular(segment.replace("-", "_")))

    # -- URL generation -------------------------------------------------------------------------------
    def named_routes(self) -> dict[str, Route]:
        return {r.name_: r for r in self.routes if r.name_}

    def has_route(self, name: str) -> bool:
        return name in self.named_routes()

    def url(self, name: str, params: dict[str, Any] | None = None) -> str:
        routes = self.named_routes()
        if name not in routes:
            raise KeyError(f"Route [{name}] not defined.")
        return routes[name].url(params)

    # -- dispatch -----------------------------------------------------------------------------------------
    def find(self, request: Request) -> tuple[Route, dict[str, Any]]:
        path = request.url.path
        method = request.method.upper()
        allowed: set[str] = set()
        for route in self.routes:
            if route.methods == ["WEBSOCKET"]:
                continue                                          # websocket routes are only reachable via a websocket handshake
            params = route.match(path)
            if params is None:
                continue
            if method in route.methods:
                return route, params
            allowed.update(route.methods)
        if self._fallback is not None and method in self._fallback.methods:
            return self._fallback, {}
        if allowed:
            if method == "OPTIONS":
                allowed.add("OPTIONS")
            raise MethodNotAllowedHttpException(sorted(allowed))
        raise NotFoundHttpException()

    def find_websocket(self, request: Request) -> tuple[Route, dict[str, Any]]:
        for route in self.routes:
            if route.methods == ["WEBSOCKET"]:
                params = route.match(request.url.path)
                if params is not None:
                    return route, params
        raise NotFoundHttpException()

    async def dispatch_websocket(self, request: Request) -> Response:
        """Run the websocket route's middleware and handler; the handler owns the connection until it returns."""
        route, params = self.find_websocket(request)
        request.set_route(route, params)
        action = self._invoker.prepare(route)
        request._prepared = action
        pipes = self.app.make("middleware.registry").resolve(self._gather_middleware(route, action), route_level=True)
        handler = self.app.make("exception.handler")

        async def run(req: Request) -> Response:
            args = await self._invoker.resolve_arguments(action.fn, route, req)
            result = action.fn(**args)
            if inspect.isawaitable(result):
                await result
            return Response(b"", 101)

        return await Pipeline(on_exception=handler.render_exception).send(request).through(pipes).then(run)

    async def dispatch(self, request: Request) -> Response:
        route, params = self.find(request)
        params.pop("__fallback__", None)
        request.set_route(route, params)

        action = self._invoker.prepare(route)
        request._prepared = action
        stack = self._gather_middleware(route, action)
        registry = self.app.make("middleware.registry")
        pipes = registry.resolve(stack, route_level=True)
        handler = self.app.make("exception.handler")

        pipeline = Pipeline(on_exception=handler.render_exception)
        return await pipeline.send(request).through(pipes).then(lambda req: self._invoker.run(route, action, req))

    def _gather_middleware(self, route: Route, action: Any) -> list[Any]:
        stack = list(route.middleware_list)
        if action.controller is not None and hasattr(action.controller, "get_middleware"):
            for mw in action.controller.get_middleware():
                if mw.applies_to(action.method_name):
                    stack.append(mw.middleware)
        excluded = {e for e in route.excluded_middleware}
        return [m for m in stack if not (isinstance(m, (str, type)) and m in excluded)]
