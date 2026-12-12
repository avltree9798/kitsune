"""Built-in global/web/api middleware."""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import re
import time
from typing import Any, Awaitable, Callable

from starlette.datastructures import Headers

from kitsune.http.exceptions import HttpException, InvalidSignatureException, ThrottleRequestsException
from kitsune.http.response import HTMLResponse, JsonResponse, Redirect, Response
from kitsune.support.str import Str

Next = Callable[[Any], Awaitable[Response]]


def _walk(data: Any, fn: Callable[[Any], Any], skip: set[str]) -> Any:
    if isinstance(data, dict):
        return {k: (v if k in skip else _walk(v, fn, skip)) for k, v in data.items()}
    if isinstance(data, list):
        return [_walk(v, fn, skip) for v in data]
    return fn(data)


class TrimStrings:
    """Trim whitespace from every string input (except sensitive keys)."""

    skip = {"current_password", "password", "password_confirmation"}

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        request._input = _walk(request._input, lambda v: v.strip() if isinstance(v, str) else v, self.skip)
        return await next(request)


class ConvertEmptyStringsToNull:
    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        request._input = _walk(request._input, lambda v: None if isinstance(v, str) and v == "" else v, set())
        return await next(request)


class HandleCors:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        cfg = self.app.make("config").get("cors", {})
        origin = request.headers.get("origin")
        if not origin or not any(Str.is_(p, request.path()) for p in cfg.get("paths", [])):
            return await next(request)
        allowed = cfg.get("allowed_origins", ["*"])
        if "*" not in allowed and origin not in allowed:
            return await next(request)

        preflight = request.method == "OPTIONS" and "access-control-request-method" in request.headers
        if preflight:
            response = Response(b"", 204)
            methods = cfg.get("allowed_methods", ["*"])
            response.headers["Access-Control-Allow-Methods"] = (
                request.headers["access-control-request-method"] if "*" in methods else ", ".join(methods)
            )
            headers = cfg.get("allowed_headers", ["*"])
            requested = request.headers.get("access-control-request-headers", "")
            response.headers["Access-Control-Allow-Headers"] = requested if "*" in headers else ", ".join(headers)
            if cfg.get("max_age"):
                response.headers["Access-Control-Max-Age"] = str(cfg["max_age"])
        else:
            response = await next(request)
            if cfg.get("exposed_headers"):
                response.headers["Access-Control-Expose-Headers"] = ", ".join(cfg["exposed_headers"])

        creds = cfg.get("supports_credentials", False)
        response.headers["Access-Control-Allow-Origin"] = origin if (creds or "*" not in allowed) else "*"
        response.headers["Vary"] = "Origin"
        if creds:
            response.headers["Access-Control-Allow-Credentials"] = "true"
        return response


class Limit:
    """A rate limit: ``Limit.per_minute(60).by(request.ip())``."""

    def __init__(self, max_attempts: int, decay_seconds: int, key: str = "") -> None:
        self.max_attempts = max_attempts
        self.decay_seconds = decay_seconds
        self.key = key
        self.response_callback: Callable[..., Response] | None = None

    @classmethod
    def per_second(cls, n: int) -> "Limit":
        return cls(n, 1)

    @classmethod
    def per_minute(cls, n: int) -> "Limit":
        return cls(n, 60)

    @classmethod
    def per_hour(cls, n: int) -> "Limit":
        return cls(n, 3600)

    @classmethod
    def per_day(cls, n: int) -> "Limit":
        return cls(n, 86400)

    @classmethod
    def none(cls) -> "Limit":
        return cls(10**12, 1)

    def by(self, key: Any) -> "Limit":
        self.key = str(key)
        return self


class RateLimiter:
    """Named limiters + fixed-window hit counting, stored in the cache so limits hold across processes (use Redis for a fleet)."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._limiters: dict[str, Callable[[Any], Limit | list[Limit]]] = {}

    def for_(self, name: str, callback: Callable[[Any], Limit | list[Limit]]) -> None:
        self._limiters[name] = callback

    def limiter(self, name: str) -> Callable[[Any], Limit | list[Limit]] | None:
        return self._limiters.get(name)

    def _cache(self) -> Any:
        return self.app.make("cache").store(self.app.make("config").get("cache.limiter"))

    async def hit(self, key: str, decay_seconds: int) -> int:
        cache = self._cache()
        await cache.add(f"{key}:timer", time.time() + decay_seconds, decay_seconds)
        return await cache.increment(key, 1, decay_seconds)

    async def attempts(self, key: str) -> int:
        return int(await self._cache().get(key, 0))

    async def available_in(self, key: str) -> int:
        reset = await self._cache().get(f"{key}:timer", 0)
        return max(0, int(reset - time.time() + 0.999)) if reset else 0

    async def too_many_attempts(self, key: str, max_attempts: int) -> bool:
        return await self.attempts(key) >= max_attempts

    async def clear(self, key: str) -> None:
        await self._cache().forget(key)
        await self._cache().forget(f"{key}:timer")


class ThrottleRequests:
    """``throttle:60,1`` (60 requests / 1 minute) or ``throttle:api`` (a named limiter)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        limiter: RateLimiter = self.app.make("rate.limiter")
        limits: list[Limit]
        if params and not params[0].isdigit():
            fn = limiter.limiter(params[0])
            if fn is None:
                raise KeyError(f"Rate limiter [{params[0]}] is not defined.")
            res = fn(request)
            limits = res if isinstance(res, list) else [res]
        else:
            max_attempts = int(params[0]) if params else 60
            minutes = float(params[1]) if len(params) > 1 else 1
            limits = [Limit(max_attempts, int(minutes * 60), request.ip() or "")]
            user_key = request.route().uri if request.route() else request.path()
            limits[0].key = f"{limits[0].key}|{user_key}"

        remaining_after = None
        for i, limit in enumerate(limits):
            key = f"throttle:{i}:{limit.key or request.ip()}"
            attempts = await limiter.hit(key, limit.decay_seconds)
            if attempts > limit.max_attempts:
                retry = await limiter.available_in(key)
                headers = {"Retry-After": str(retry), "X-RateLimit-Limit": str(limit.max_attempts), "X-RateLimit-Remaining": "0"}
                if limit.response_callback:
                    return limit.response_callback(request, headers)
                raise ThrottleRequestsException("Too Many Attempts.", headers)
            remaining_after = (limit.max_attempts, limit.max_attempts - attempts)

        response = await next(request)
        if remaining_after:
            response.headers["X-RateLimit-Limit"] = str(remaining_after[0])
            response.headers["X-RateLimit-Remaining"] = str(remaining_after[1])
        return response


class ValidateSignature:
    """``signed``: only allow URLs produced by ``URL.signed_route`` / ``temporary_signed_route`` that are untampered and unexpired."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        if not self.app.make("url").has_valid_signature(request):
            raise InvalidSignatureException()
        return await next(request)


class TrustProxies:
    """Honour ``X-Forwarded-Proto/Host/Port`` — but only from peers listed in ``app.trusted_proxies`` (``"*"`` trusts every peer)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        nets = self.app.make("config").get("app.trusted_proxies", []) or []
        peer = request.client.host if request.client else None
        if nets and peer and ("*" in nets or request._trusted_proxies() and _peer_in(peer, request._trusted_proxies())):
            scope = request.scope
            proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
            if proto in ("http", "https"):
                scope["scheme"] = proto
            host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
            if host and re.fullmatch(r"[A-Za-z0-9.\-_]+(:\d{1,5})?|\[[0-9A-Fa-f:.]+\](:\d{1,5})?", host):
                scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"host"] + [(b"host", host.encode("latin-1"))]
            request._headers = Headers(scope=scope)
            request.__dict__.pop("_url", None)                  # recompute the URL with the corrected scheme/host
        return await next(request)


def _peer_in(peer: str, networks: list[Any]) -> bool:
    import ipaddress

    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in n for n in networks)


class ValidateHost:
    """Rejects requests whose ``Host`` is not in ``app.trusted_hosts`` (fnmatch patterns), defeating Host-header poisoning."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        patterns = self.app.make("config").get("app.trusted_hosts", []) or []
        if patterns:
            host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower() if not (request.headers.get("host") or "").startswith("[") else request.headers.get("host", "").lower()
            if not any(fnmatch.fnmatchcase(host, p.lower()) for p in patterns):
                raise HttpException(400, "Invalid host.")
        return await next(request)


class PreventRequestsDuringMaintenance:
    """While ``storage/framework/down`` exists, answer 503 — except for ``--except`` paths and holders of the secret cookie."""

    COOKIE = "kitsune_maintenance"

    def __init__(self, app: Any) -> None:
        self.app = app

    def _file(self) -> str:
        return self.app.storage_path("framework", "down")

    def _token(self, secret: str) -> str:
        from kitsune.support.crypt import derive, parse_key

        key = derive(parse_key(self.app.make("config").get("app.key")), "maintenance")
        return hmac.new(key, secret.encode(), hashlib.sha256).hexdigest()

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        path = self._file()
        if not os.path.exists(path):
            return await next(request)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        secret = data.get("secret")
        if secret and request.url.path.strip("/") == secret:
            response = Redirect("/")
            response.set_cookie(self.COOKIE, self._token(secret), max_age=12 * 3600, httponly=True, samesite="lax")
            return response
        if secret and hmac.compare_digest(request.cookies.get(self.COOKIE, ""), self._token(secret)):
            return await next(request)
        excepts = list(data.get("except", [])) + list(self.app.make("config").get("app.maintenance_except", []) or [])
        if any(Str.is_(p.strip("/"), request.path()) for p in excepts):
            return await next(request)
        if data.get("redirect"):
            return Redirect(data["redirect"])
        status = int(data.get("status", 503))
        headers = {"Retry-After": str(data["retry"])} if data.get("retry") else {}
        if data.get("refresh"):
            headers["Refresh"] = str(data["refresh"])
        if request.expects_json():
            return JsonResponse({"message": "Service Unavailable"}, status, headers)
        views = self.app.make("view")
        if data.get("render") and views.exists(data["render"]):
            return HTMLResponse(views.make(data["render"], {"status": status}).render(), status, headers)
        raise HttpException(status, "Service Unavailable", headers)
