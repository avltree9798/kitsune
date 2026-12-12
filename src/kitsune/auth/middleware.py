from __future__ import annotations

import hashlib
import hmac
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


class RequirePassword:
    """``password.confirm``: sensitive routes need the password re-entered within ``auth.password_timeout`` seconds."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        import time

        confirmed = request.session.get("auth.password_confirmed_at", 0)
        if time.time() - float(confirmed or 0) > int(self.app.make("config").get("auth.password_timeout", 10800)):
            if request.expects_json():
                from kitsune.http.response import JsonResponse

                return JsonResponse({"message": "Password confirmation required."}, 423)
            router = self.app.make("router")
            request.session.put("url.intended", request.full_url())
            return Redirect(router.url("password.confirm") if router.has_route("password.confirm") else "/")
        return await next(request)


class AuthenticateWithBasicAuth:
    """``auth.basic``: stateless HTTP Basic authentication (credentials are checked on every request, nothing is stored)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        import base64

        from kitsune.http.response import Response as PlainResponse

        header = request.headers.get("authorization", "")
        field = params[0] if params else self.app.make("config").get("auth.basic_field", "email")
        if header.lower().startswith("basic "):
            try:
                username, _, password = base64.b64decode(header[6:], validate=True).decode().partition(":")
            except (ValueError, UnicodeError):
                username = password = ""
            guard = self.app.make("auth").guard()
            if username and await guard.attempt({field: username, "password": password}, login=False):
                user = await guard.provider.retrieve_by_credentials({field: username})
                guard.set_user(user)
                return await next(request)
        return PlainResponse("Invalid credentials.", 401, {"WWW-Authenticate": 'Basic realm="Kitsune", charset="UTF-8"'})


class AuthenticateSession:
    """``auth.session``: a password change (or ``logout_other_devices``) ends every other session of that user."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        guard = self.app.make("auth").guard()
        user = await guard.user() if request.has_session() else None
        if user is not None and hasattr(guard, "session_key") and request.session.get(guard.session_key) is not None:
            current = hashlib.sha256(str(user.get_auth_password()).encode()).hexdigest()
            stored = request.session.get(f"password_hash_{guard.name}")
            if stored is None:
                request.session.put(f"password_hash_{guard.name}", current)
            elif not hmac.compare_digest(str(stored), current):
                await guard.logout()
                request.session.flush()
                raise AuthenticationException("Unauthenticated.")
        return await next(request)
