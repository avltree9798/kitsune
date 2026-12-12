from __future__ import annotations

from typing import Any, Awaitable, Callable

from kitsune.http.exceptions import AuthenticationException
from kitsune.http.response import Redirect, Response
from kitsune.support.helpers import import_string

Next = Callable[[Any], Awaitable[Response]]


class Authenticate:
    """``auth`` or ``auth:api`` — pass if any listed guard authenticates the request."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *guards: str) -> Response:
        auth = self.app.make("auth")
        names = list(guards) or [auth.config.get("defaults", {}).get("guard", "web")]
        for name in names:
            if await auth.guard(name).check():
                auth.should_use(name)
                return await next(request)
        raise AuthenticationException("Unauthenticated.", guards=names)


class RedirectIfAuthenticated:
    """``guest`` — keeps logged-in users away from login/register pages."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *guards: str) -> Response:
        auth = self.app.make("auth")
        for name in (list(guards) or [auth.config.get("defaults", {}).get("guard", "web")]):
            if await auth.guard(name).check():
                return Redirect(auth.config.get("home", "/"))
        return await next(request)


class Authorise:
    """``can:update,post`` — authorises ``update`` against the bound route model ``post``."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, ability: str, *models: str) -> Response:
        router = self.app.make("router")
        await router._invoker.bind_models(request)
        args: list[Any] = []
        for m in models:
            if m in request._bound:
                args.append(request._bound[m])
            elif m in request.route_params:
                args.append(request.route_params[m])
            else:
                args.append(import_string(m))
        await self.app.make("gate").authorise(ability, *args)
        return await next(request)
