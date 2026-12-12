"""AuthManager (Laravel's ``Auth``): resolves guards by name and proxies to the default."""

from __future__ import annotations

from typing import Any, Callable

from kitsune.auth.guards import Guard, RequestGuard, SessionGuard, TokenGuard
from kitsune.auth.providers import ModelUserProvider
from kitsune.http.context import current_request


class AuthManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._guards: dict[str, Guard] = {}
        self._custom: dict[str, Callable[..., Any]] = {}
        self._request_guards: dict[str, Callable[..., Any]] = {}
        self._acting_as: dict[str, Any] = {}

    @property
    def config(self) -> dict[str, Any]:
        return self.app.make("config").get("auth", {})

    def default_guard_name(self) -> str:
        req = current_request()
        if req is not None and getattr(req, "_default_guard", None):
            return req._default_guard
        return self.config.get("defaults", {}).get("guard", "web")

    def should_use(self, name: str) -> None:
        req = current_request()
        if req is not None:
            req._default_guard = name

    def guard(self, name: str | None = None) -> Guard:
        name = name or self.default_guard_name()
        if name not in self._guards:
            self._guards[name] = self._resolve(name)
        return self._guards[name]

    def _resolve(self, name: str) -> Guard:
        cfg = self.config.get("guards", {}).get(name)
        if cfg is None:
            raise KeyError(f"Auth guard [{name}] is not defined.")
        provider = self._provider(cfg.get("provider", "users"))
        driver = cfg.get("driver")
        if driver in self._custom:
            return self._custom[driver](name, provider, self, cfg)
        if driver == "session":
            return SessionGuard(name, provider, self)
        if driver == "token":
            return TokenGuard(name, provider, self, cfg)
        if driver in self._request_guards:
            return RequestGuard(name, provider, self, self._request_guards[driver])
        raise ValueError(f"Auth driver [{driver}] for guard [{name}] is not defined.")

    def _provider(self, name: str) -> Any:
        cfg = self.config.get("providers", {}).get(name)
        if cfg is None:
            raise KeyError(f"Auth provider [{name}] is not defined.")
        return ModelUserProvider(self.app, cfg)

    def extend(self, driver: str, factory: Callable[..., Guard]) -> None:
        self._custom[driver] = factory

    def via_request(self, driver: str, callback: Callable[..., Any]) -> None:
        self._request_guards[driver] = callback

    # -- package-style helpers -------------------------------------------------------------------------------------------
    def verification_routes(self) -> None:
        from kitsune.auth.verification import register_verification_routes

        register_verification_routes(self.app)

    async def confirm_password(self, password: str) -> bool:
        """Mark the session as having recently confirmed ``password`` (used with the ``password.confirm`` middleware)."""
        import time

        guard = self.guard()
        user = await guard.user()
        request = current_request()
        if user is None or request is None or not self.app.make("hash").check(password, user.get_auth_password()):
            return False
        request.session.put("auth.password_confirmed_at", time.time())
        return True

    async def logout_other_devices(self, password: str) -> bool:
        """Re-hash the password and rotate the remember token: every *other* session fails ``auth.session`` and logs out."""
        import hashlib
        import secrets

        guard = self.guard()
        user = await guard.user()
        request = current_request()
        if user is None or request is None or not self.app.make("hash").check(password, user.get_auth_password()):
            return False
        user.password = self.app.make("hash").make(password)
        if hasattr(user, "remember_token"):
            user.remember_token = secrets.token_urlsafe(40)
        await user.save()
        request.session.put(f"password_hash_{guard.name}", hashlib.sha256(user.password.encode()).hexdigest())
        return True

    # -- testing --------------------------------------------------------------------------------
    def acting_as(self, user: Any, guard: str | None = None) -> None:
        self._acting_as[guard or self.config.get("defaults", {}).get("guard", "web")] = user

    # -- proxies to the default guard ---------------------------------------------------------------
    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)
        return getattr(self.guard(), item)
