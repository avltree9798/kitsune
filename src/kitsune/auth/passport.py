"""Passport: an OAuth 2.0 server (RFC 6749, PKCE RFC 7636) issuing RS256 JWT access tokens.

Grants: authorisation code (with PKCE), client credentials, password, refresh token and personal access tokens. Register
``kitsune.auth.passport.PassportServiceProvider``, run ``shokunin passport:keys`` and ``shokunin migrate``, add :class:`HasApiTokens` to the user model and protect
routes with ``auth:api`` (a guard with ``driver: passport``), ``scopes:a,b`` / ``scope:a,b`` and ``client``.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

from kitsune.auth.guards import Guard
from kitsune.database import Model
from kitsune.foundation.provider import ServiceProvider
from kitsune.http.context import current_request
from kitsune.http.exceptions import AuthenticationException, AuthorisationException, HttpException
from kitsune.http.response import JsonResponse, Redirect
from kitsune.support import jwt


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> _dt.datetime:
    return _dt.datetime.now().replace(microsecond=0)


class OAuthError(HttpException):
    """An RFC 6749 error response: ``{"error": ..., "error_description": ...}``."""

    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(status, description)
        self.error, self.description = error, description


# ---- models -----------------------------------------------------------------------------------------------------------------------------
class Client(Model):
    __table__ = "oauth_clients"
    __fillable__ = ["id", "user_id", "name", "secret", "provider", "redirect", "personal_access_client", "password_client", "revoked"]
    __hidden__ = ["secret"]
    __incrementing__ = False

    id: str
    user_id: Optional[str] = None
    name: str
    secret: Optional[str] = None
    provider: Optional[str] = None
    redirect: str = ""
    personal_access_client: bool = False
    password_client: bool = False
    revoked: bool = False
    created_at: Optional[_dt.datetime] = None
    updated_at: Optional[_dt.datetime] = None

    @property
    def redirect_uris(self) -> list[str]:
        return [u.strip() for u in (self.redirect or "").split(",") if u.strip()]

    @property
    def confidential(self) -> bool:
        return bool(self.secret)

    def verify_secret(self, supplied: str | None) -> bool:
        return bool(self.secret) and bool(supplied) and hmac.compare_digest(self.secret, _sha256(supplied))


class AuthCode(Model):
    __incrementing__ = False
    __table__ = "oauth_auth_codes"
    __primary_key__ = "id"

    id: str
    user_id: str
    client_id: str
    scopes: Optional[str] = None
    revoked: bool = False
    redirect_uri: Optional[str] = None
    code_challenge: Optional[str] = None
    code_challenge_method: Optional[str] = None
    expires_at: Optional[_dt.datetime] = None


class AccessToken(Model):
    __incrementing__ = False
    __table__ = "oauth_access_tokens"
    __primary_key__ = "id"

    id: str
    user_id: Optional[str] = None
    client_id: str
    name: Optional[str] = None
    scopes: Optional[str] = None
    revoked: bool = False
    created_at: Optional[_dt.datetime] = None
    updated_at: Optional[_dt.datetime] = None
    expires_at: Optional[_dt.datetime] = None

    @property
    def scope_list(self) -> list[str]:
        return json.loads(self.scopes) if self.scopes else []

    def can(self, scope: str) -> bool:
        return "*" in self.scope_list or scope in self.scope_list

    def cant(self, scope: str) -> bool:
        return not self.can(scope)

    async def revoke(self) -> None:
        self.revoked = True
        await self.save()
        await RefreshToken.where("access_token_id", self.id).update({"revoked": True})


class RefreshToken(Model):
    __incrementing__ = False
    __table__ = "oauth_refresh_tokens"
    __primary_key__ = "id"

    id: str
    access_token_id: str
    revoked: bool = False
    expires_at: Optional[_dt.datetime] = None


# ---- registry of scopes and settings ---------------------------------------------------------------------------------------------------------
@dataclass
class Scope:
    id: str
    description: str


class HasApiTokens:
    """Passport's mixin (the Sanctum one has the same method names; use only one of them on a model)."""

    _passport_token: AccessToken | None = None

    async def create_token(self, name: str, scopes: list[str] | None = None) -> "IssuedToken":
        from kitsune.foundation.application import Application

        return await Application.get_instance().make("passport").personal_access_token(self, name, scopes or [])

    def tokens(self) -> Any:
        return AccessToken.where("user_id", str(self.get_key())).where("revoked", False)  # type: ignore[attr-defined]

    def token(self) -> AccessToken | None:
        return self._passport_token

    def with_access_token(self, token: AccessToken | None) -> Any:
        object.__setattr__(self, "_passport_token", token)
        return self

    def token_can(self, scope: str) -> bool:
        return self._passport_token is not None and self._passport_token.can(scope)

    def token_cant(self, scope: str) -> bool:
        return not self.token_can(scope)


@dataclass
class IssuedToken:
    access_token: str
    token: AccessToken


class Passport:
    """The server itself (``app.make("passport")``): key handling, scope registry, token issuing and the grants."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._scopes: dict[str, str] = {}

    # -- configuration ---------------------------------------------------------------------------------------------------------------
    def setting(self, key: str, default: Any = None) -> Any:
        return self.app.make("config").get(f"passport.{key}", default)

    def tokens_can(self, scopes: dict[str, str]) -> None:
        self._scopes.update(scopes)

    @property
    def scopes(self) -> list[Scope]:
        return [Scope(i, d) for i, d in self._scopes.items()]

    def _key(self, which: str) -> bytes:
        inline = self.setting(f"{which}_key")
        if inline:
            return inline.encode() if isinstance(inline, str) else inline
        path = Path(self.app.storage_path(f"oauth-{which}.key"))
        if not path.is_file():
            raise RuntimeError(f"Passport's {which} key is missing: run `shokunin passport:keys` (or set passport.{which}_key).")
        return path.read_bytes()

    def _days(self, key: str, default: int) -> _dt.timedelta:
        return _dt.timedelta(days=float(self.setting(key, default)))

    # -- scopes ------------------------------------------------------------------------------------------------------------------------
    def normalise_scopes(self, requested: str | list[str] | None, client: Client | None = None, allow_wildcard: bool = False) -> list[str]:
        scopes = requested.split() if isinstance(requested, str) else list(requested or [])
        if not scopes:
            scopes = list(self.setting("default_scopes", []))
        known = set(self._scopes) | ({"*"} if allow_wildcard else set())
        for scope in scopes:
            if scope not in known:
                raise OAuthError("invalid_scope", f"The requested scope is invalid, unknown, or malformed. Check the `{scope}` scope.")
        return list(dict.fromkeys(scopes))

    # -- tokens ----------------------------------------------------------------------------------------------------------------------
    async def issue(self, client: Client, user_id: str | None, scopes: list[str], name: str | None = None, lifetime: _dt.timedelta | None = None,
                    with_refresh: bool = True) -> dict[str, Any]:
        token_id = secrets.token_hex(40)
        expires = _now() + (lifetime or self._days("tokens_expire_in", 15))
        token = await AccessToken.create({"id": token_id, "user_id": user_id, "client_id": client.id, "name": name, "scopes": json.dumps(scopes), "revoked": False,
                                          "expires_at": expires})
        now = int(time.time())
        claims = {"aud": client.id, "jti": token_id, "iat": now, "nbf": now, "exp": int(expires.timestamp()), "sub": user_id or "", "scopes": scopes}
        response: dict[str, Any] = {"token_type": "Bearer", "expires_in": int(expires.timestamp()) - now, "access_token": jwt.encode(claims, self._key("private"))}
        if with_refresh:
            refresh = secrets.token_urlsafe(60)
            await RefreshToken.create({"id": _sha256(refresh), "access_token_id": token_id, "revoked": False, "expires_at": _now() + self._days("refresh_tokens_expire_in", 30)})
            response["refresh_token"] = refresh
        response["_token"] = token
        return response

    async def personal_access_token(self, user: Any, name: str, scopes: list[str]) -> IssuedToken:
        client = await Client.where("personal_access_client", True).where("revoked", False).first()
        if client is None:
            raise RuntimeError("Personal access tokens need a personal access client: run `shokunin passport:client --personal`.")
        if scopes:
            self.normalise_scopes(scopes, client, allow_wildcard=True)
        issued = await self.issue(client, str(user.get_key()), scopes, name, self._days("personal_access_tokens_expire_in", 180), with_refresh=False)
        return IssuedToken(issued["access_token"], issued["_token"])

    async def validate_bearer(self, bearer: str) -> AccessToken | None:
        try:
            claims = jwt.decode(bearer, self._key("public"))
        except (jwt.InvalidToken, ValueError):
            return None
        token = await AccessToken.find(claims.get("jti", ""))
        if token is None or token.revoked or (token.expires_at is not None and token.expires_at <= _now()):
            return None
        client = await Client.find(token.client_id)
        if client is None or client.revoked:
            return None
        return token

    # -- clients -----------------------------------------------------------------------------------------------------------------------
    async def create_client(self, name: str, redirect: str = "", user_id: str | None = None, confidential: bool = True, personal: bool = False,
                            password: bool = False, provider: str | None = None) -> tuple[Client, str | None]:
        """``(client, plain secret)``; the secret is shown once and only its hash is stored."""
        secret = secrets.token_urlsafe(40) if confidential else None
        client = await Client.create({"id": secrets.token_hex(16), "user_id": user_id, "name": name, "secret": _sha256(secret) if secret else None, "provider": provider,
                                      "redirect": redirect, "personal_access_client": personal, "password_client": password, "revoked": False})
        return client, secret

    async def authenticate_client(self, request: Any) -> Client:
        client_id, secret = request.input("client_id"), request.input("client_secret")
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                client_id, _, secret = base64.b64decode(header[6:]).decode().partition(":")
            except Exception:
                raise OAuthError("invalid_client", "Client authentication failed", 401)
        client = await Client.find(str(client_id)) if client_id else None
        if client is None or client.revoked:
            raise OAuthError("invalid_client", "Client authentication failed", 401)
        if client.confidential and not client.verify_secret(secret):
            raise OAuthError("invalid_client", "Client authentication failed", 401)
        return client

    # -- the token endpoint ---------------------------------------------------------------------------------------------------------------
    async def token_endpoint(self, request: Any) -> dict[str, Any]:
        grant = request.input("grant_type")
        handlers = {"authorization_code": self._authorisation_code, "client_credentials": self._client_credentials, "password": self._password, "refresh_token": self._refresh}
        if grant not in handlers:
            raise OAuthError("unsupported_grant_type", "The authorization grant type is not supported by the authorization server.")
        client = await self.authenticate_client(request)
        issued = await handlers[grant](request, client)
        issued.pop("_token", None)
        return issued

    async def _client_credentials(self, request: Any, client: Client) -> dict[str, Any]:
        if not client.confidential:
            raise OAuthError("unauthorized_client", "Public clients cannot use the client credentials grant.", 401)
        return await self.issue(client, None, self.normalise_scopes(request.input("scope"), client), with_refresh=False)

    async def _password(self, request: Any, client: Client) -> dict[str, Any]:
        if not client.password_client:
            raise OAuthError("unauthorized_client", "The client is not authorized to use the password grant.", 401)
        provider = self.app.make("auth").guard().provider
        user = await provider.retrieve_by_credentials({"email": request.input("username")})
        if user is None or not await provider.validate_credentials(user, {"password": request.input("password")}):
            raise OAuthError("invalid_grant", "The user credentials were incorrect.")
        return await self.issue(client, str(user.get_key()), self.normalise_scopes(request.input("scope"), client))

    async def _authorisation_code(self, request: Any, client: Client) -> dict[str, Any]:
        code = request.input("code")
        record = await AuthCode.find(_sha256(code)) if code else None
        if record is None or record.client_id != client.id or record.revoked or (record.expires_at is not None and record.expires_at <= _now()):
            raise OAuthError("invalid_grant", "The authorization code is invalid, expired, revoked or was issued to another client.")
        record.revoked = True                                              # a code works once, whatever happens next
        await record.save()
        if (record.redirect_uri or "") != (request.input("redirect_uri") or ""):
            raise OAuthError("invalid_grant", "The redirect URI does not match the one used in the authorization request.")
        if record.code_challenge:
            verifier = request.input("code_verifier") or ""
            computed = verifier if record.code_challenge_method == "plain" else base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if not verifier or not hmac.compare_digest(computed, record.code_challenge):
                raise OAuthError("invalid_grant", "The code verifier does not match the code challenge.")
        elif not client.confidential:
            raise OAuthError("invalid_grant", "Public clients must use PKCE.")
        return await self.issue(client, record.user_id, json.loads(record.scopes or "[]"))

    async def _refresh(self, request: Any, client: Client) -> dict[str, Any]:
        supplied = request.input("refresh_token")
        record = await RefreshToken.find(_sha256(supplied)) if supplied else None
        if record is None or record.revoked or (record.expires_at is not None and record.expires_at <= _now()):
            raise OAuthError("invalid_grant", "The refresh token is invalid.")
        old = await AccessToken.find(record.access_token_id)
        if old is None or old.client_id != client.id:
            raise OAuthError("invalid_grant", "The refresh token is invalid.")
        scopes = old.scope_list
        if request.input("scope"):
            narrowed = request.input("scope").split()
            if not set(narrowed) <= set(scopes):
                raise OAuthError("invalid_scope", "The requested scope is invalid, unknown, or malformed.")
            scopes = narrowed
        await old.revoke()                                                  # rotation: the old access and refresh tokens die with this exchange
        return await self.issue(client, old.user_id, scopes)

    # -- the authorisation endpoint -----------------------------------------------------------------------------------------------------------------
    async def validate_authorisation_request(self, request: Any) -> dict[str, Any]:
        client = await Client.find(str(request.input("client_id") or ""))
        if client is None or client.revoked:
            raise OAuthError("invalid_client", "Client authentication failed", 401)
        redirect = request.input("redirect_uri")
        if not redirect or redirect not in client.redirect_uris:            # exact match only: never redirect to an unregistered URI
            raise OAuthError("invalid_request", "The redirect URI is missing or does not match a registered one.")
        if request.input("response_type") != "code":
            raise OAuthError("unsupported_response_type", "The authorization server does not support this response type.")
        challenge, method = request.input("code_challenge"), request.input("code_challenge_method") or "plain"
        if challenge and method not in ("S256", "plain"):
            raise OAuthError("invalid_request", "The code challenge method must be S256 or plain.")
        if not challenge and not client.confidential:
            raise OAuthError("invalid_request", "Public clients must use PKCE (code_challenge).")
        return {"client_id": client.id, "redirect_uri": redirect, "scopes": self.normalise_scopes(request.input("scope"), client), "state": request.input("state"),
                "code_challenge": challenge, "code_challenge_method": method if challenge else None}

    async def approve(self, auth_request: dict[str, Any], user: Any) -> str:
        code = secrets.token_urlsafe(60)
        await AuthCode.create({"id": _sha256(code), "user_id": str(user.get_key()), "client_id": auth_request["client_id"], "scopes": json.dumps(auth_request["scopes"]), "revoked": False,
                               "redirect_uri": auth_request["redirect_uri"], "code_challenge": auth_request["code_challenge"], "code_challenge_method": auth_request["code_challenge_method"],
                               "expires_at": _now() + _dt.timedelta(minutes=float(self.setting("auth_code_minutes", 10)))})
        return self._redirect(auth_request, {"code": code})

    @staticmethod
    def _redirect(auth_request: dict[str, Any], params: dict[str, Any]) -> str:
        if auth_request.get("state"):
            params = {**params, "state": auth_request["state"]}
        base = auth_request["redirect_uri"]
        return f"{base}{'&' if urlparse(base).query else '?'}{urlencode(params)}"

    def deny(self, auth_request: dict[str, Any]) -> str:
        return self._redirect(auth_request, {"error": "access_denied", "error_description": "The resource owner or authorization server denied the request."})


# ---- guard and middleware -----------------------------------------------------------------------------------------------------------------------------
class PassportGuard(Guard):
    def __init__(self, name: str, provider: Any, manager: Any, config: dict[str, Any], app: Any) -> None:
        super().__init__(name, provider, manager)
        self.config, self.app = config, app

    async def _resolve_user(self) -> Any:
        request = current_request()
        bearer = request.bearer_token() if request is not None else None
        if not bearer:
            return None
        token = await self.app.make("passport").validate_bearer(bearer)
        if token is None or token.user_id is None:
            return None
        user = await self.provider.retrieve_by_id(token.user_id)
        if user is not None and hasattr(user, "with_access_token"):
            user.with_access_token(token)
        return user


class MissingScopeException(AuthorisationException):
    def __init__(self, scopes: list[str]) -> None:
        super().__init__("Invalid scope(s) provided.")
        self.scopes = scopes


async def _bearer_token(request: Any) -> AccessToken:
    from kitsune.foundation.application import Application

    bearer = request.bearer_token()
    token = await Application.get_instance().make("passport").validate_bearer(bearer) if bearer else None
    if token is None:
        raise AuthenticationException("Unauthenticated.")
    return token


class CheckScopes:
    """``scopes:a,b``: the token must have *all* of them (it must belong to a user: use ``client`` for client-credentials tokens)."""

    async def handle(self, request: Any, next: Any, *scopes: str) -> Any:
        token = await _bearer_token(request)
        if token.user_id is None:
            raise AuthenticationException("Unauthenticated.")
        if any(token.cant(s) for s in scopes):
            raise MissingScopeException(list(scopes))
        return await next(request)


class CheckForAnyScope:
    async def handle(self, request: Any, next: Any, *scopes: str) -> Any:
        token = await _bearer_token(request)
        if token.user_id is None:
            raise AuthenticationException("Unauthenticated.")
        if not any(token.can(s) for s in scopes):
            raise MissingScopeException(list(scopes))
        return await next(request)


class CheckClientCredentials:
    """``client``: a valid client-credentials token (no user) carrying the listed scopes."""

    async def handle(self, request: Any, next: Any, *scopes: str) -> Any:
        token = await _bearer_token(request)
        if token.user_id is not None or any(token.cant(s) for s in scopes):
            raise AuthenticationException("Unauthenticated.")
        request.state.oauth_client_id = token.client_id
        return await next(request)


# ---- routes ----------------------------------------------------------------------------------------------------------------------------------------------
class PassportController:
    def __init__(self, passport: Passport) -> None:
        self.passport = passport

    async def token(self, request: Any) -> Any:
        try:
            return JsonResponse(await self.passport.token_endpoint(request), headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
        except OAuthError as exc:
            return JsonResponse({"error": exc.error, "error_description": exc.description, "message": exc.description}, exc.status_code,
                                {"Cache-Control": "no-store", "WWW-Authenticate": 'Basic realm="oauth"'} if exc.status_code == 401 else {"Cache-Control": "no-store"})

    async def authorise(self, request: Any) -> Any:
        try:
            auth_request = await self.passport.validate_authorisation_request(request)
        except OAuthError as exc:
            return JsonResponse({"error": exc.error, "error_description": exc.description, "message": exc.description}, exc.status_code)
        user = await request.user()
        request.session.put("passport.auth_request", auth_request)
        client = await Client.find(auth_request["client_id"])
        if self.passport.setting("skip_authorization", False) or await self._already_authorised(user, client, auth_request["scopes"]):
            return Redirect(await self.passport.approve(request.session.pull("passport.auth_request"), user))
        scopes = [s for s in self.passport.scopes if s.id in auth_request["scopes"]]
        if request.expects_json():
            return JsonResponse({"client": {"id": client.id, "name": client.name}, "scopes": [{"id": s.id, "description": s.description} for s in scopes]})
        from kitsune.view.factory import view

        return view("passport::authorize", {"client": client, "scopes": scopes, "user": user})

    @staticmethod
    async def _already_authorised(user: Any, client: Client, scopes: list[str]) -> bool:
        for token in await AccessToken.where("user_id", str(user.get_key())).where("client_id", client.id).where("revoked", False).get():
            if token.expires_at and token.expires_at > _now() and set(scopes) <= set(token.scope_list):
                return True
        return False

    async def approve(self, request: Any) -> Any:
        auth_request = request.session.pull("passport.auth_request")
        if not auth_request:
            raise HttpException(400, "There is no authorization request in progress.")
        return Redirect(await self.passport.approve(auth_request, await request.user()))

    async def deny(self, request: Any) -> Any:
        auth_request = request.session.pull("passport.auth_request")
        if not auth_request:
            raise HttpException(400, "There is no authorization request in progress.")
        return Redirect(self.passport.deny(auth_request))

    async def scopes(self, request: Any) -> Any:
        return [{"id": s.id, "description": s.description} for s in self.passport.scopes]

    async def tokens(self, request: Any) -> Any:
        user = await request.user()
        return [{"id": t.id, "client_id": t.client_id, "name": t.name, "scopes": t.scope_list, "expires_at": t.expires_at} for t in await user.tokens().get()]

    async def revoke(self, request: Any, token_id: str) -> Any:
        user = await request.user()
        token = await AccessToken.find(token_id)
        if token is None or token.user_id != str(user.get_key()):
            raise HttpException(404, "Not Found")
        await token.revoke()
        return JsonResponse(None, 204)


class PassportServiceProvider(ServiceProvider):
    ignore_migrations = False

    def register(self) -> None:
        config = self.app.make("config")
        for key, default in (("default_scopes", []), ("tokens_expire_in", 15), ("refresh_tokens_expire_in", 30), ("personal_access_tokens_expire_in", 180),
                             ("auth_code_minutes", 10), ("skip_authorization", False), ("routes", True), ("prefix", "oauth"), ("migrations", True)):
            if not config.has(f"passport.{key}"):
                config.set(f"passport.{key}", default)
        if not config.has("auth.guards.api"):
            config.set("auth.guards.api", {"driver": "passport", "provider": config.get("auth.guards.web.provider", "users")})
        self.app.singleton("passport", lambda c: Passport(c))
        app = self.app
        self.app.make("auth").extend("passport", lambda name, provider, manager, cfg: PassportGuard(name, provider, manager, cfg, app))
        self.app.make("middleware.registry").alias({"scopes": CheckScopes, "scope": CheckForAnyScope, "client": CheckClientCredentials})
        self.commands(_commands())

    def boot(self) -> None:
        config = self.app.make("config")
        if not self.ignore_migrations and config.get("passport.migrations", True):
            self.load_migrations_from(str(Path(__file__).parent / "migrations"))
        self.load_views_from(str(Path(__file__).parent / "views"), "passport")
        if not config.get("passport.routes", True):
            return
        router, controller = self.app.make("router"), PassportController(self.app.make("passport"))
        prefix = "/" + str(config.get("passport.prefix", "oauth")).strip("/")
        router.post(f"{prefix}/token", controller.token).name("passport.token")
        router.get(f"{prefix}/authorize", controller.authorise).middleware("web", "auth").name("passport.authorizations.authorize")
        router.post(f"{prefix}/authorize", controller.approve).middleware("web", "auth").name("passport.authorizations.approve")
        router.delete(f"{prefix}/authorize", controller.deny).middleware("web", "auth").name("passport.authorizations.deny")
        router.get(f"{prefix}/scopes", controller.scopes).name("passport.scopes.index")
        router.get(f"{prefix}/tokens", controller.tokens).middleware("auth:api").name("passport.tokens.index")
        router.delete(f"{prefix}/tokens/{{token_id}}", controller.revoke).middleware("auth:api").name("passport.tokens.destroy")


def _commands() -> list[type]:
    from kitsune.console.command import Command

    class PassportKeys(Command):
        signature = "passport:keys {--force : Overwrite existing keys} {--length=4096 : The RSA key length}"
        description = "Create the encryption keys for API authentication"
        boots_services = False

        async def handle(self) -> int:
            private, public = Path(self.app.storage_path("oauth-private.key")), Path(self.app.storage_path("oauth-public.key"))
            if (private.exists() or public.exists()) and not self.option("force"):
                self.error("Encryption keys already exist. Use the --force option to overwrite them.")
                return 1
            private_pem, public_pem = jwt.generate_rsa_keys(int(self.option("length")))
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_bytes(private_pem)
            private.chmod(0o600)
            public.write_bytes(public_pem)
            self.info("Encryption keys generated successfully.")
            return 0

    class PassportClient(Command):
        signature = ("passport:client {--personal : Create a personal access token client} {--password : Create a password grant client} {--public : Create a public (PKCE) client} "
                     "{--name= : The name of the client} {--redirect_uri= : The authorization callback URL}")
        description = "Create a client for issuing access tokens"

        async def handle(self) -> int:
            passport = self.app.make("passport")
            name = self.option("name") or ("Personal Access Client" if self.option("personal") else "Client")
            client, secret = await passport.create_client(name, self.option("redirect_uri") or "", confidential=not self.option("public"), personal=bool(self.option("personal")),
                                                          password=bool(self.option("password")))
            self.info("New client created successfully.")
            self.line(f"Client ID: {client.id}")
            if secret:
                self.line(f"Client secret: {secret}")
            return 0

    class PassportPurge(Command):
        signature = "passport:purge {--revoked : Only purge revoked tokens and codes} {--expired : Only purge expired tokens and codes}"
        description = "Purge revoked and / or expired tokens and authentication codes"

        async def handle(self) -> int:
            both = not self.option("revoked") and not self.option("expired")
            now, removed = _now(), 0
            for model in (AccessToken, AuthCode, RefreshToken):
                if both or self.option("revoked"):
                    removed += await model.where("revoked", True).delete()
                if both or self.option("expired"):
                    removed += await model.where("expires_at", "<", now).delete()
            self.info(f"{removed} record(s) purged.")
            return 0

    return [PassportKeys, PassportClient, PassportPurge]
