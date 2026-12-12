from kitsune.foundation.provider import ServiceProvider
from kitsune.http.cookies import AddQueuedCookiesToResponse, EncryptCookies
from kitsune.session.middleware import StartSession, VerifyCsrfToken
from kitsune.session.store import SessionManager, Store


class SessionServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("session", lambda c: SessionManager(c))
        self.app.alias("session", SessionManager)
        from kitsune.session.proxy import CurrentSession

        self.app.singleton("session.store", lambda c: CurrentSession())
        registry = self.app.make("middleware.registry")
        registry.group("web", [EncryptCookies, AddQueuedCookiesToResponse, StartSession, VerifyCsrfToken])
        registry.alias({"session": StartSession, "csrf": VerifyCsrfToken})


__all__ = ["SessionManager", "SessionServiceProvider", "StartSession", "Store", "VerifyCsrfToken"]
