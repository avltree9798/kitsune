from kitsune.auth.authenticatable import Authenticatable
from kitsune.auth.gate import Gate, GateResponse
from kitsune.auth.hashing import HashManager
from kitsune.auth.manager import AuthManager
from kitsune.auth.middleware import (
    AuthenticateSession, AuthenticateWithBasicAuth, Authenticate, Authorise, RedirectIfAuthenticated, RequirePassword,
)
from kitsune.auth.passwords import PasswordBroker, ResetPassword
from kitsune.auth.verification import EnsureEmailIsVerified, MustVerifyEmail, Verified, VerifyEmail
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
        registry.alias({"auth": Authenticate, "guest": RedirectIfAuthenticated, "can": Authorise, "verified": EnsureEmailIsVerified,
                        "password.confirm": RequirePassword, "auth.basic": AuthenticateWithBasicAuth, "auth.session": AuthenticateSession})
        self.app.singleton("auth.password", lambda c: PasswordBroker(c))
        registry.priority_list = [*registry.priority_list, Authenticate, AuthenticateWithBasicAuth, AuthenticateSession, EnsureEmailIsVerified, RequirePassword, Authorise]


__all__ = [
    "AuthenticateSession", "AuthenticateWithBasicAuth", "EnsureEmailIsVerified", "MustVerifyEmail", "PasswordBroker", "RequirePassword", "ResetPassword",
    "Verified", "VerifyEmail", "Authenticatable", "Authenticate", "AuthManager", "AuthServiceProvider", "Authorise", "Gate",
    "GateResponse", "HashManager", "RedirectIfAuthenticated",
]
