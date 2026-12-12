"""The foundation provider: router, kernel, exception handler, middleware defaults, route loading."""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import time
from typing import Any
from urllib.parse import unquote

from kitsune.foundation.provider import ServiceProvider
from kitsune.http.cookies import AddQueuedCookiesToResponse, EncryptCookies
from kitsune.http.handler import ExceptionHandler
from kitsune.http.static import ServePublicFiles
from kitsune.http.kernel import Kernel
from kitsune.http.middleware import (
    ConvertEmptyStringsToNull,
    HandleCors,
    Limit,
    PreventRequestsDuringMaintenance,
    RateLimiter,
    ThrottleRequests,
    TrimStrings,
    TrustProxies,
    ValidateHost,
    ValidateSignature,
)
from kitsune.http.middleware_registry import MiddlewareRegistry
from kitsune.routing.router import Router
from kitsune.support.crypt import Crypt
from kitsune.client import HttpClient
from kitsune.support.concurrency import ConcurrencyManager
from kitsune.support.process import ProcessManager
from kitsune.support.redis import RedisManager


class UrlGenerator:
    def __init__(self, app: Any) -> None:
        self.app = app

    # -- signed URLs -----------------------------------------------------------------------------------------
    def _signing_key(self) -> bytes:
        from kitsune.support.crypt import derive, parse_key

        return derive(parse_key(self.app.make("config").get("app.key")), "signed-urls")

    def _sign(self, url: str) -> str:
        """HMAC of ``url`` with its *path* percent-decoded, because that is what the server hands back on validation."""
        path, sep, query = url.partition("?")
        return hmac.new(self._signing_key(), (unquote(path) + sep + query).encode(), hashlib.sha256).hexdigest()

    def signed_route(self, name: str, params: dict[str, Any] | None = None, expiration: int | float | _dt.timedelta | None = None,
                     absolute: bool = True) -> str:
        """A URL carrying an HMAC ``signature`` (and optional ``expires``) so tampering is detectable.

        The signature covers the *path and query* only, never the host: the host varies behind proxies and across domains,
        and an attacker gains nothing by changing it.
        """
        params = dict(params or {})
        if expiration is not None:
            seconds = expiration.total_seconds() if isinstance(expiration, _dt.timedelta) else expiration
            params["expires"] = int(time.time() + seconds)
        relative = self.route(name, params, absolute=False)
        signed = f"{relative}{'&' if '?' in relative else '?'}signature={self._sign(relative)}"
        return self.to(signed) if absolute else signed

    def temporary_signed_route(self, name: str, expiration: int | float | _dt.timedelta, params: dict[str, Any] | None = None,
                               absolute: bool = True) -> str:
        return self.signed_route(name, params, expiration, absolute)

    def has_valid_signature(self, request: Any) -> bool:
        raw_query = request.url.query
        parts = [p for p in raw_query.split("&") if p and not p.startswith("signature=")]
        supplied = next((p[10:] for p in raw_query.split("&") if p.startswith("signature=")), "")
        original = request.url.path + ("?" + "&".join(parts) if parts else "")
        if not supplied or not hmac.compare_digest(supplied, self._sign(original)):
            return False
        expires = request.query_params.get("expires")
        return not (expires is not None and (not str(expires).isdigit() or int(expires) < time.time()))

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
        app.singleton("process", lambda c: ProcessManager(c))
        app.singleton("http", lambda c: HttpClient(c))
        app.singleton("concurrency", lambda c: ConcurrencyManager())
        app.singleton("redis", lambda c: RedisManager(c))
        app.singleton("crypt", lambda c: Crypt(c))
        app.alias("crypt", Crypt)
        app.singleton("url", lambda c: UrlGenerator(c))
        app.alias("url", UrlGenerator)
        app.singleton("socialite", lambda c: _socialite(c))
        app.singleton("rate.limiter", lambda c: _default_limiter(c))
        app.alias("rate.limiter", RateLimiter)

        registry: MiddlewareRegistry = app.make("middleware.registry")
        registry.global_middleware = [PreventRequestsDuringMaintenance, TrustProxies, ValidateHost, ServePublicFiles, AddQueuedCookiesToResponse, HandleCors, TrimStrings, ConvertEmptyStringsToNull]
        registry.alias({"throttle": ThrottleRequests, "signed": ValidateSignature, "encrypt.cookies": EncryptCookies})
        registry.groups.setdefault("api", [])   # like Laravel, both groups always exist

    async def shutdown(self) -> None:
        await self.app.make("redis").close()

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


def _default_limiter(app: Any) -> RateLimiter:
    limiter = RateLimiter(app)
    limiter.for_("api", lambda request: Limit.per_minute(60).by(request.ip() or "unknown"))
    return limiter


def _socialite(app: Any) -> Any:
    from kitsune.auth.socialite import SocialiteManager

    return SocialiteManager(app)
