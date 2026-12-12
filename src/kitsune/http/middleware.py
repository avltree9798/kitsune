"""Built-in global/web/api middleware."""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from kitsune.http.exceptions import InvalidSignatureException, ThrottleRequestsException
from kitsune.http.response import Response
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
