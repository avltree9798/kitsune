"""Sanctum: hashed personal access tokens with abilities and expiry, plus cookie (SPA) authentication.

Register ``kitsune.auth.sanctum.SanctumServiceProvider`` (``app.providers``), mix :class:`HasApiTokens` into the user model, and protect routes with
``auth:sanctum`` (plus ``abilities:a,b`` / ``ability:a,b``). Tokens look like ``<id>|<40 random chars>``; only a SHA-256 hash is stored.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from kitsune.auth.guards import Guard
from kitsune.database import Model
from kitsune.foundation.provider import ServiceProvider
from kitsune.http.context import current_request
from kitsune.http.exceptions import AuthorisationException


def _class_path(cls: type) -> str:
    return f"{cls.__module__}:{cls.__qualname__}"


class PersonalAccessToken(Model):
    __table__ = "personal_access_tokens"
    __fillable__ = ["tokenable_type", "tokenable_id", "name", "token", "abilities", "expires_at"]

    id: Optional[int] = None
    tokenable_type: str
    tokenable_id: str
    name: str
    token: str
    abilities: Optional[str] = None
    last_used_at: Optional[_dt.datetime] = None
    expires_at: Optional[_dt.datetime] = None
    created_at: Optional[_dt.datetime] = None
    updated_at: Optional[_dt.datetime] = None

    @staticmethod
    def hash(plain: str) -> str:
        return hashlib.sha256(plain.encode()).hexdigest()

    @property
    def ability_list(self) -> list[str]:
        return json.loads(self.abilities) if self.abilities else []

    def can(self, ability: str) -> bool:
        abilities = self.ability_list
        return "*" in abilities or ability in abilities

    def cant(self, ability: str) -> bool:
        return not self.can(ability)

    def expired(self, minutes: int | None = None) -> bool:
        now = _dt.datetime.now()
        if self.expires_at is not None and self.expires_at <= now:
            return True
        return bool(minutes) and self.created_at is not None and self.created_at + _dt.timedelta(minutes=minutes) <= now

    @classmethod
    async def find_token(cls, plain: str) -> "PersonalAccessToken | None":
        """Look a bearer token up. ``<id>|<secret>`` is checked by id then compared in constant time; a bare secret is matched by its hash."""
        if "|" in plain:
            token_id, _, secret = plain.partition("|")
            if not token_id.isdigit():
                return None
            found = await cls.find(int(token_id))
            return found if found is not None and hmac.compare_digest(found.token, cls.hash(secret)) else None
        return await cls.where("token", cls.hash(plain)).first()


@dataclass
class NewAccessToken:
    access_token: PersonalAccessToken
    plain_text_token: str


class HasApiTokens:
    """Mixin for the user model."""

    _access_token: PersonalAccessToken | None = None

    async def create_token(self, name: str, abilities: list[str] | None = None, expires_at: _dt.datetime | None = None) -> NewAccessToken:
        from kitsune.foundation.application import Application

        secret = secrets.token_urlsafe(30)[:40]
        prefix = Application.get_instance().make("config").get("sanctum.token_prefix", "") or ""
        token = await PersonalAccessToken.create({"tokenable_type": _class_path(type(self)), "tokenable_id": str(self.get_key()), "name": name, "token": PersonalAccessToken.hash(secret),
                                                  "abilities": json.dumps(abilities if abilities is not None else ["*"]), "expires_at": expires_at})
        return NewAccessToken(token, f"{prefix}{token.id}|{secret}")

    def tokens(self) -> Any:
        return PersonalAccessToken.where("tokenable_type", _class_path(type(self))).where("tokenable_id", str(self.get_key()))

    def current_access_token(self) -> PersonalAccessToken | None:
        return self._access_token

    def with_access_token(self, token: PersonalAccessToken | None) -> Any:
        object.__setattr__(self, "_access_token", token)
        return self

    def token_can(self, ability: str) -> bool:
        return self._access_token is not None and self._access_token.can(ability)

    def token_cant(self, ability: str) -> bool:
        return not self.token_can(ability)


class SanctumGuard(Guard):
    def __init__(self, name: str, provider: Any, manager: Any, config: dict[str, Any], app: Any) -> None:
        super().__init__(name, provider, manager)
        self.config, self.app = config, app

    def _setting(self, key: str, default: Any = None) -> Any:
        return self.app.make("config").get(f"sanctum.{key}", default)

    def _stateful(self, request: Any) -> bool:
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        host = urlparse(origin).netloc if origin else ""
        return bool(host) and any(host == s or host.split(":")[0] == s for s in self._setting("stateful", []))

    async def _resolve_user(self) -> Any:
        request = current_request()
        if request is None:
            return None
        if self._stateful(request) and request.has_session():
            for name in self._setting("guard", ["web"]):
                user = await self.manager.guard(name).user()
                if user is not None:
                    return user
        plain = request.bearer_token()
        if not plain:
            return None
        prefix = self._setting("token_prefix", "") or ""
        if prefix and plain.startswith(prefix):
            plain = plain[len(prefix):]
        token = await PersonalAccessToken.find_token(plain)
        if token is None or token.expired(self._setting("expiration")):
            return None
        model = self.provider.model
        if token.tokenable_type != _class_path(model):
            return None
        user = await self.provider.retrieve_by_id(token.tokenable_id)
        if user is None:
            return None
        if hasattr(user, "with_access_token"):
            user.with_access_token(token)
        now = _dt.datetime.now().replace(microsecond=0)
        if token.last_used_at is None or (now - token.last_used_at).total_seconds() >= 60:      # at most one write a minute per token
            token.last_used_at = now
            await token.save()
        return user

    async def logout(self) -> None:
        user = await self.user()
        token = user.current_access_token() if user is not None and hasattr(user, "current_access_token") else None
        if token is not None:
            await token.delete()
        st = self._state()
        st["user"], st["resolved"] = None, True
        self.manager._acting_as.pop(self.name, None)


class MissingAbilityException(AuthorisationException):
    def __init__(self, abilities: list[str]) -> None:
        super().__init__("Invalid ability provided.")
        self.abilities = abilities


class CheckAbilities:
    """``abilities:a,b``: the token must have *all* of them."""

    async def handle(self, request: Any, next: Any, *abilities: str) -> Any:
        user = await request.user()
        token = user.current_access_token() if user is not None and hasattr(user, "current_access_token") else None
        if user is None or token is None:
            from kitsune.http.exceptions import AuthenticationException

            raise AuthenticationException("Unauthenticated.")
        for ability in abilities:
            if token.cant(ability):
                raise MissingAbilityException(list(abilities))
        return await next(request)


class CheckForAnyAbility:
    """``ability:a,b``: the token needs *at least one*."""

    async def handle(self, request: Any, next: Any, *abilities: str) -> Any:
        user = await request.user()
        token = user.current_access_token() if user is not None and hasattr(user, "current_access_token") else None
        if user is None or token is None:
            from kitsune.http.exceptions import AuthenticationException

            raise AuthenticationException("Unauthenticated.")
        if not any(token.can(a) for a in abilities):
            raise MissingAbilityException(list(abilities))
        return await next(request)


class PruneExpiredTokens:
    """Built lazily so importing this module never needs the console package."""

    @staticmethod
    def command() -> type:
        from kitsune.console.command import Command

        class SanctumPruneExpired(Command):
            signature = "sanctum:prune-expired {--hours=24 : Remove tokens that expired at least this many hours ago}"
            description = "Prune tokens expired for more than N hours"

            async def handle(self) -> int:
                cutoff = _dt.datetime.now() - _dt.timedelta(hours=float(self.option("hours") or 24))
                removed = await PersonalAccessToken.where("expires_at", "<", cutoff).delete()
                expiration = self.app.make("config").get("sanctum.expiration")
                if expiration:
                    removed += await PersonalAccessToken.where("created_at", "<", cutoff - _dt.timedelta(minutes=int(expiration))).delete()
                self.info(f"{removed} token(s) pruned successfully.")
                return 0

        return SanctumPruneExpired


class SanctumServiceProvider(ServiceProvider):
    ignore_migrations = False

    def register(self) -> None:
        config = self.app.make("config")
        for key, default in (("stateful", ["localhost", "127.0.0.1", "127.0.0.1:8000", "localhost:8000"]), ("guard", ["web"]), ("expiration", None), ("token_prefix", "")):
            if not config.has(f"sanctum.{key}"):
                config.set(f"sanctum.{key}", default)
        if not config.has("auth.guards.sanctum"):
            config.set("auth.guards.sanctum", {"driver": "sanctum", "provider": config.get("auth.guards.web.provider", "users")})
        app = self.app
        self.app.make("auth").extend("sanctum", lambda name, provider, manager, cfg: SanctumGuard(name, provider, manager, cfg, app))
        self.app.make("middleware.registry").alias({"abilities": CheckAbilities, "ability": CheckForAnyAbility})
        self.commands([PruneExpiredTokens.command()])

    def boot(self) -> None:
        if not self.ignore_migrations and self.app.make("config").get("sanctum.migrations", True):
            self.load_migrations_from(str(Path(__file__).parent / "migrations"))
        self.app.make("router").get("/sanctum/csrf-cookie", self._csrf_cookie).middleware("web").name("sanctum.csrf-cookie")

    @staticmethod
    def _csrf_cookie() -> Any:
        from kitsune.http.response import Response

        return Response(b"", 204)
