"""Cookie middleware and helpers: encryption, queued cookies (Laravel's ``Cookie`` facade)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from kitsune.http.context import current_request
from kitsune.http.response import Response
from kitsune.support.crypt import DecryptException

Next = Callable[[Any], Awaitable[Response]]


@dataclass
class Cookie:
    name: str
    value: str
    minutes: int = 0
    path: str = "/"
    domain: str | None = None
    secure: bool = False
    http_only: bool = True
    same_site: str | None = "lax"

    def apply(self, response: Response) -> None:
        response.set_cookie(self.name, self.value, max_age=self.minutes * 60 if self.minutes else None, path=self.path,
                            domain=self.domain, secure=self.secure, httponly=self.http_only, samesite=self.same_site)


def cookie(name: str, value: str, minutes: int = 0, **options: Any) -> Cookie:
    """``cookie('theme', 'dark', 60)``: build a cookie to attach with ``response.with_cookie`` or queue."""
    return Cookie(name, value, minutes, **options)


def forget_cookie(name: str, path: str = "/", domain: str | None = None) -> Cookie:
    return Cookie(name, "", -1, path=path, domain=domain)


def queue_cookie(spec: Cookie) -> None:
    """Attach ``spec`` to whatever response the current request produces."""
    request = current_request()
    if request is None:
        raise RuntimeError("Cookies can only be queued during a request.")
    request.state.queued_cookies = [*getattr(request.state, "queued_cookies", []), spec]


class AddQueuedCookiesToResponse:
    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        response = await next(request)
        queued = getattr(request.state, "queued_cookies", [])
        request.state.queued_cookies = []                       # applied once, by the innermost instance
        for spec in queued:
            if spec.minutes < 0:
                response.delete_cookie(spec.name, path=spec.path, domain=spec.domain)
            else:
                spec.apply(response)
        return response


class EncryptCookies:
    """Encrypts outgoing cookie values and decrypts incoming ones; anything tampered with is treated as absent."""

    except_: list[str] = []

    def __init__(self, app: Any) -> None:
        self.app = app

    def _skip(self, name: str) -> bool:
        return name in self.except_ or name in (self.app.make("config").get("session.encrypt_except", []) or [])

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        crypt = self.app.make("crypt")
        clean: dict[str, str] = {}
        for name, value in request.cookies.items():
            if self._skip(name):
                clean[name] = value
                continue
            try:
                clean[name] = crypt.decrypt_string(value)
            except DecryptException:
                continue
        request._cookies = clean
        response = await next(request)
        rewritten: list[tuple[bytes, bytes]] = []
        for key, raw in response.raw_headers:
            if key == b"set-cookie":
                line = raw.decode("latin-1")
                name, _, rest = line.partition("=")
                value, sep, attrs = rest.partition(";")
                value = value.strip('"')
                if value and not self._skip(name):
                    raw = f"{name}={crypt.encrypt_string(value)}{sep}{attrs}".encode("latin-1")
            rewritten.append((key, raw))
        response.raw_headers[:] = rewritten
        return response
