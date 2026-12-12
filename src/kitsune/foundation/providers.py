"""The foundation provider: router, kernel, exception handler, middleware defaults, route loading."""

from __future__ import annotations

from typing import Any

from kitsune.foundation.provider import ServiceProvider
from kitsune.http.handler import ExceptionHandler
from kitsune.http.kernel import Kernel
from kitsune.http.middleware import (
    ConvertEmptyStringsToNull,
    HandleCors,
    Limit,
    RateLimiter,
    ThrottleRequests,
    TrimStrings,
)
from kitsune.http.middleware_registry import MiddlewareRegistry
from kitsune.routing.router import Router


class UrlGenerator:
    def __init__(self, app: Any) -> None:
        self.app = app

    def route(self, name: str, params: dict[str, Any] | None = None, absolute: bool = False) -> str:
        path = self.app.make("router").url(name, params)
        return self.to(path) if absolute else path

    def to(self, path: str = "") -> str:
        if path.startswith(("http://", "https://", "//")):
            return path
        root = str(self.app.make("config").get("app.url", "")).rstrip("/")
        return f"{root}/{path.lstrip('/')}" if path else root

    def asset(self, path: str) -> str:
        return "/" + path.lstrip("/")


class FoundationServiceProvider(ServiceProvider):
    def register(self) -> None:
        app = self.app
        app.singleton("router", lambda c: Router(c))
        app.alias("router", Router)
        app.singleton("middleware.registry", lambda c: MiddlewareRegistry(c))
        app.alias("middleware.registry", MiddlewareRegistry)
        app.singleton("exception.handler", lambda c: ExceptionHandler(c))
        app.alias("exception.handler", ExceptionHandler)
        app.singleton("kernel", lambda c: Kernel(c))
        app.singleton("url", lambda c: UrlGenerator(c))
        app.alias("url", UrlGenerator)
        app.singleton("rate.limiter", lambda c: _default_limiter())
        app.alias("rate.limiter", RateLimiter)

        registry: MiddlewareRegistry = app.make("middleware.registry")
        registry.global_middleware = [HandleCors, TrimStrings, ConvertEmptyStringsToNull]
        registry.alias({"throttle": ThrottleRequests})
        registry.groups.setdefault("api", [])   # like Laravel, both groups always exist

    def boot(self) -> None:
        app = self.app
        registry: MiddlewareRegistry = app.make("middleware.registry")
        handler: ExceptionHandler = app.make("exception.handler")
        for cb in app.make("_builder.middleware"):
            cb(registry)
        for cb in app.make("_builder.exceptions"):
            cb(handler)

        routing = app.route_files or {}
        router: Router = app.make("router")
        if routing.get("health"):
            from kitsune.http.response import HTMLResponse

            router.get(routing["health"], lambda: HTMLResponse("<!doctype html><title>OK</title>Application up"))
        if routing.get("web"):
            router.middleware("web").group(app.base_path(routing["web"]))
        if routing.get("api"):
            router.prefix(routing.get("api_prefix", "api")).middleware("api").group(app.base_path(routing["api"]))


def _default_limiter() -> RateLimiter:
    limiter = RateLimiter()
    limiter.for_("api", lambda request: Limit.per_minute(60).by(request.ip() or "unknown"))
    return limiter
