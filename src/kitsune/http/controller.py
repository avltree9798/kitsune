"""Base controller with per-controller middleware and authorisation helpers."""

from __future__ import annotations

from typing import Any

from kitsune.http.context import current_request


class ControllerMiddleware:
    def __init__(self, middleware: Any, only: list[str] | None = None, except_: list[str] | None = None) -> None:
        self.middleware = middleware
        self._only = only
        self._except = except_

    def only(self, *methods: str) -> "ControllerMiddleware":
        self._only = list(methods)
        return self

    def except_(self, *methods: str) -> "ControllerMiddleware":
        self._except = list(methods)
        return self

    def applies_to(self, method: str) -> bool:
        if self._only is not None and method not in self._only:
            return False
        if self._except is not None and method in self._except:
            return False
        return True


class AuthorisesRequests:
    async def authorise(self, ability: str, *arguments: Any) -> Any:
        request = current_request()
        gate = request.app.make("gate")
        return await gate.authorise(ability, *arguments)


class Controller(AuthorisesRequests):
    """Extend this. Register controller middleware in ``__init__``::

        def __init__(self):
            super().__init__()
            self.middleware('auth', only=['store', 'update'])
    """

    def middleware(self, middleware: Any, only: list[str] | None = None, except_: list[str] | None = None) -> ControllerMiddleware:
        cm = ControllerMiddleware(middleware, only, except_)
        self.__dict__.setdefault("_controller_middleware", []).append(cm)
        return cm

    def get_middleware(self) -> list[ControllerMiddleware]:
        return self.__dict__.get("_controller_middleware", [])
