from kitsune.auth.authenticatable import Authenticatable
from kitsune.auth.gate import Gate, GateResponse
from kitsune.auth.hashing import HashManager
from kitsune.auth.manager import AuthManager
from kitsune.auth.middleware import Authenticate, Authorise, RedirectIfAuthenticated
from kitsune.foundation.provider import ServiceProvider


class AuthServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("hash", lambda c: HashManager(c))
        self.app.alias("hash", HashManager)
        self.app.singleton("auth", lambda c: AuthManager(c))
        self.app.alias("auth", AuthManager)
        self.app.singleton("gate", lambda c: Gate(c))
        self.app.alias("gate", Gate)
        registry = self.app.make("middleware.registry")
        registry.alias({"auth": Authenticate, "guest": RedirectIfAuthenticated, "can": Authorise})
        registry.priority_list = [*registry.priority_list, Authenticate, Authorise]


__all__ = [
    "Authenticatable", "Authenticate", "AuthManager", "AuthServiceProvider", "Authorise", "Gate",
    "GateResponse", "HashManager", "RedirectIfAuthenticated",
]
