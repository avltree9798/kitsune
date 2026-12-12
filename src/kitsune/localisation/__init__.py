from __future__ import annotations

from typing import Any, Awaitable, Callable

from kitsune.foundation.provider import ServiceProvider
from kitsune.http.response import Response
from kitsune.localisation.translator import Translator, plural_index

Next = Callable[[Any], Awaitable[Response]]


class SetLocale:
    """``locale`` middleware: picks the request's locale from the session, then ``Accept-Language``, among ``app.available_locales``."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        translator: Translator = self.app.make("translator")
        available = list(self.app.make("config").get("app.available_locales", [translator.locale()]))
        chosen = None
        if request.has_session():
            stored = request.session.get("locale")
            chosen = stored if stored in available else None
        chosen = chosen or translator.negotiate(request.headers.get("accept-language"), available)
        with translator.with_locale(chosen or translator.locale()):      # restored afterwards: the locale never outlives the request
            response = await next(request)
            response.headers["Content-Language"] = translator.locale()
        return response


class LocalisationServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("translator", lambda c: Translator(c))
        self.app.alias("translator", Translator)
        self.app.make("middleware.registry").alias({"locale": SetLocale})


__all__ = ["LocalisationServiceProvider", "SetLocale", "Translator", "plural_index"]
