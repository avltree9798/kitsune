"""StartSession and VerifyCsrfToken."""

from __future__ import annotations

import hmac
from typing import Any, Awaitable, Callable

from kitsune.http.exceptions import TokenMismatchException
from kitsune.http.response import Redirect, Response
from kitsune.support.str import Str

Next = Callable[[Any], Awaitable[Response]]


class StartSession:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        manager = self.app.make("session")
        cfg = manager.config
        cookie_name = cfg.get("cookie", "kitsune_session")
        sid = manager.unsign(request.cookies.get(cookie_name))
        store = manager.build(sid)
        cookie_driver = cfg.get("driver") == "cookie"
        if cookie_driver:                                    # the session *is* the (encrypted) cookie
            store.handler.payload = request.cookies.get(f"{cookie_name}_data", "")
        await store.start()
        request.set_session(store)

        response = await next(request)

        if request.method == "GET" and not request.ajax() and not request.wants_json() and response.status_code < 400 and not isinstance(response, Redirect):
            store.set_previous_url(request.full_url())
        await store.save()
        lifetime = int(cfg.get("lifetime", 120)) * 60
        if cookie_driver:
            response.set_cookie(f"{cookie_name}_data", store.handler.payload, max_age=lifetime, path=cfg.get("path", "/"),
                                domain=cfg.get("domain"), secure=bool(cfg.get("secure", False)), httponly=True,
                                samesite=str(cfg.get("same_site", "lax")).lower() or None)
        response.set_cookie(
            cookie_name, manager.sign(store.id), max_age=lifetime, path=cfg.get("path", "/"),
            domain=cfg.get("domain"), secure=bool(cfg.get("secure", False)),
            httponly=bool(cfg.get("http_only", True)), samesite=str(cfg.get("same_site", "lax")).lower() or None,
        )
        return response


class VerifyCsrfToken:
    """Rejects state-changing requests without a valid CSRF token (``_token`` field or ``X-CSRF-TOKEN`` header)."""

    except_: list[str] = []

    def __init__(self, app: Any) -> None:
        self.app = app

    def _excluded(self, request: Any) -> bool:
        patterns = list(self.except_) + list(self.app.make("config").get("session.csrf_except", []))
        return any(Str.is_(p.strip("/"), request.path().strip("/")) for p in patterns)

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        reading = request.method in ("GET", "HEAD", "OPTIONS")
        if not (reading or self.app.running_unit_tests() or self._excluded(request)):
            expected = request.session.token() or ""
            supplied = request.input("_token") or request.headers.get("x-csrf-token") or request.headers.get("x-xsrf-token") or ""
            if not expected or not hmac.compare_digest(str(supplied), str(expected)):
                raise TokenMismatchException()
        response = await next(request)
        if request.has_session():
            response.set_cookie("XSRF-TOKEN", request.session.token(), path="/", samesite="lax", httponly=False)
        return response
