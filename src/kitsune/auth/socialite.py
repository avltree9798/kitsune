"""Socialite: sign in with OAuth 2 providers (GitHub, Google, Facebook, GitLab, Bitbucket, LinkedIn, Slack, X).

``return await Socialite.driver("github").redirect()`` sends the visitor away; in the callback ``user = await Socialite.driver("github").user()``.
Credentials live in ``config/services.py`` (``services.github.client_id`` / ``client_secret`` / ``redirect``).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any, Callable
from urllib.parse import urlencode

import httpx

from kitsune.http.exceptions import HttpException
from kitsune.http.response import Redirect


class InvalidStateException(HttpException):
    def __init__(self) -> None:
        super().__init__(400, "Invalid state: the sign-in request did not start on this site.")


class SocialiteException(HttpException):
    def __init__(self, message: str) -> None:
        super().__init__(502, message)


class SocialiteUser:
    """The normalised user every provider maps to."""

    def __init__(self, **attributes: Any) -> None:
        self.id = attributes.get("id")
        self.nickname = attributes.get("nickname")
        self.name = attributes.get("name")
        self.email = attributes.get("email")
        self.avatar = attributes.get("avatar")
        self.user: dict[str, Any] = attributes.get("user") or {}
        self.token: str | None = None
        self.refresh_token: str | None = None
        self.expires_in: int | None = None
        self.approved_scopes: list[str] = []

    def set_token(self, token: str, refresh: str | None = None, expires_in: int | None = None, scopes: list[str] | None = None) -> "SocialiteUser":
        self.token, self.refresh_token, self.expires_in, self.approved_scopes = token, refresh, expires_in, scopes or []
        return self

    def get_id(self) -> Any:
        return self.id

    def get_email(self) -> str | None:
        return self.email

    def get_name(self) -> str | None:
        return self.name

    def get_nickname(self) -> str | None:
        return self.nickname

    def get_avatar(self) -> str | None:
        return self.avatar

    def get_raw(self) -> dict[str, Any]:
        return self.user


class Provider:
    """An OAuth 2 authorisation-code provider. Subclasses set the URLs and ``map_user``."""

    name = "provider"
    auth_url = ""
    token_url = ""
    user_url = ""
    scope_separator = ","
    default_scopes: list[str] = []
    uses_pkce = False
    token_basic_auth = False

    def __init__(self, app: Any, config: dict[str, Any], client: httpx.AsyncClient | None = None) -> None:
        self.app, self.config, self._client = app, config, client
        self.scopes: list[str] = list(self.default_scopes)
        self._parameters: dict[str, str] = {}
        self._stateless = False
        self._pkce = self.uses_pkce
        self._redirect_url: str | None = None
        for key in ("client_id", "client_secret", "redirect"):
            if not config.get(key):
                raise ValueError(f"The [{self.name}] provider needs services.{self.name}.{key}.")

    # -- fluent configuration ----------------------------------------------------------------------------------------------------------------
    def stateless(self) -> "Provider":
        self._stateless = True
        return self

    def with_scopes(self, scopes: list[str]) -> "Provider":
        self.scopes = list(dict.fromkeys([*self.scopes, *scopes]))
        return self

    def set_scopes(self, scopes: list[str]) -> "Provider":
        self.scopes = list(scopes)
        return self

    def with_(self, parameters: dict[str, str]) -> "Provider":
        self._parameters.update(parameters)
        return self

    def with_pkce(self) -> "Provider":
        self._pkce = True
        return self

    def redirect_url(self, url: str) -> "Provider":
        self._redirect_url = url
        return self

    # -- the flow ------------------------------------------------------------------------------------------------------------------------
    def _session(self) -> Any:
        from kitsune.http.context import current_request

        request = current_request()
        if request is None or not request.has_session():
            raise RuntimeError("Socialite needs a session (the web middleware group), or call stateless().")
        return request.session

    def _redirect_uri(self) -> str:
        return self._redirect_url or self.config["redirect"]

    def auth_url_for(self, state: str | None, challenge: str | None = None) -> str:
        fields: dict[str, str] = {"client_id": self.config["client_id"], "redirect_uri": self._redirect_uri(), "scope": self.scope_separator.join(self.scopes), "response_type": "code"}
        if state:
            fields["state"] = state
        if challenge:
            fields.update(code_challenge=challenge, code_challenge_method="S256")
        fields.update(self._parameters)
        return f"{self.auth_url}?{urlencode(fields)}"

    async def redirect(self) -> Redirect:
        state = challenge = None
        if not self._stateless:
            state = secrets.token_urlsafe(30)
            self._session().put(f"socialite.{self.name}.state", state)
        if self._pkce:
            verifier = secrets.token_urlsafe(64)
            if self._stateless:
                raise RuntimeError("PKCE needs a session to remember the code verifier: it cannot be combined with stateless().")
            self._session().put(f"socialite.{self.name}.verifier", verifier)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return Redirect(self.auth_url_for(state, challenge))

    async def _http(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if self._client is not None:
            return await self._client.request(method, url, **kwargs)
        async with httpx.AsyncClient(timeout=15) as client:
            return await client.request(method, url, **kwargs)

    def _check_state(self, request: Any) -> None:
        if self._stateless:
            return
        expected = self._session().pull(f"socialite.{self.name}.state")
        supplied = request.input("state")
        if not expected or not supplied or not secrets.compare_digest(str(expected), str(supplied)):
            raise InvalidStateException()

    def token_fields(self, code: str) -> dict[str, str]:
        fields = {"grant_type": "authorization_code", "code": code, "redirect_uri": self._redirect_uri()}
        if not self.token_basic_auth:
            fields.update(client_id=self.config["client_id"], client_secret=self.config["client_secret"])
        if self._pkce and not self._stateless:
            verifier = self._session().pull(f"socialite.{self.name}.verifier")
            if verifier:
                fields["code_verifier"] = verifier
        return fields

    async def exchange(self, code: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"data": self.token_fields(code), "headers": {"Accept": "application/json"}}
        if self.token_basic_auth:
            kwargs["auth"] = (self.config["client_id"], self.config["client_secret"])
        response = await self._http("POST", self.token_url, **kwargs)
        body = response.json() if response.content else {}
        if response.status_code >= 300 or "access_token" not in body:
            raise SocialiteException(f"{self.name}: could not exchange the code ({body.get('error_description') or body.get('error') or response.status_code}).")
        return body

    async def user(self, request: Any = None) -> SocialiteUser:
        from kitsune.http.context import current_request

        request = request or current_request()
        if request is None:
            raise RuntimeError("user() must be called while handling a request.")
        if request.input("error"):
            raise SocialiteException(f"{self.name}: {request.input('error_description') or request.input('error')}")
        self._check_state(request)
        code = request.input("code")
        if not code:
            raise HttpException(400, "The provider did not send an authorisation code.")
        tokens = await self.exchange(code)
        user = await self.user_from_token(tokens["access_token"])
        scopes = str(tokens.get("scope", "")).replace(",", " ").split()
        return user.set_token(tokens["access_token"], tokens.get("refresh_token"), int(tokens["expires_in"]) if tokens.get("expires_in") else None, scopes)

    async def user_from_token(self, token: str) -> SocialiteUser:
        response = await self._http("GET", self.user_url, headers=self.user_headers(token), params=self.user_params(token))
        if response.status_code >= 300:
            raise SocialiteException(f"{self.name}: could not fetch the user ({response.status_code}).")
        raw = response.json()
        return (await self.map_user(raw, token)).set_token(token)

    def user_headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def user_params(self, token: str) -> dict[str, str]:
        return {}

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        raise NotImplementedError


class GitHubProvider(Provider):
    name = "github"
    auth_url = "https://github.com/login/oauth/authorize"
    token_url = "https://github.com/login/oauth/access_token"
    user_url = "https://api.github.com/user"
    default_scopes = ["user:email"]

    def user_headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github.v3+json"}

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        email = raw.get("email")
        if not email and "user:email" in self.scopes:
            response = await self._http("GET", "https://api.github.com/user/emails", headers=self.user_headers(token))
            if response.status_code < 300:
                emails = response.json()
                email = next((e["email"] for e in emails if e.get("primary") and e.get("verified")), None) or next((e["email"] for e in emails if e.get("primary")), None)
        return SocialiteUser(id=raw.get("id"), nickname=raw.get("login"), name=raw.get("name"), email=email, avatar=raw.get("avatar_url"), user=raw)


class GoogleProvider(Provider):
    name = "google"
    auth_url = "https://accounts.google.com/o/oauth2/auth"
    token_url = "https://oauth2.googleapis.com/token"
    user_url = "https://www.googleapis.com/oauth2/v3/userinfo"
    scope_separator = " "
    default_scopes = ["openid", "profile", "email"]

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        return SocialiteUser(id=raw.get("sub"), nickname=raw.get("nickname"), name=raw.get("name"), email=raw.get("email"), avatar=raw.get("picture"), user=raw)


class FacebookProvider(Provider):
    name = "facebook"
    version = "v19.0"
    auth_url = "https://www.facebook.com/v19.0/dialog/oauth"
    token_url = "https://graph.facebook.com/v19.0/oauth/access_token"
    user_url = "https://graph.facebook.com/v19.0/me"
    default_scopes = ["email"]

    def user_params(self, token: str) -> dict[str, str]:
        import hmac

        params = {"access_token": token, "fields": "name,email,gender,verified,link"}
        params["appsecret_proof"] = hmac.new(self.config["client_secret"].encode(), token.encode(), hashlib.sha256).hexdigest()
        return params

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        avatar = f"https://graph.facebook.com/{self.version}/{raw.get('id')}/picture?width=1920"
        return SocialiteUser(id=raw.get("id"), nickname=None, name=raw.get("name"), email=raw.get("email"), avatar=avatar, user=raw)


class GitLabProvider(Provider):
    name = "gitlab"
    auth_url = "https://gitlab.com/oauth/authorize"
    token_url = "https://gitlab.com/oauth/token"
    user_url = "https://gitlab.com/api/v4/user"
    scope_separator = " "
    default_scopes = ["read_user"]

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        return SocialiteUser(id=raw.get("id"), nickname=raw.get("username"), name=raw.get("name"), email=raw.get("email"), avatar=raw.get("avatar_url"), user=raw)


class BitbucketProvider(Provider):
    name = "bitbucket"
    auth_url = "https://bitbucket.org/site/oauth2/authorize"
    token_url = "https://bitbucket.org/site/oauth2/access_token"
    user_url = "https://api.bitbucket.org/2.0/user"
    default_scopes = ["email"]
    token_basic_auth = True

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        email = None
        response = await self._http("GET", "https://api.bitbucket.org/2.0/user/emails", headers=self.user_headers(token))
        if response.status_code < 300:
            email = next((e["email"] for e in response.json().get("values", []) if e.get("is_primary") and e.get("is_confirmed")), None)
        return SocialiteUser(id=raw.get("uuid"), nickname=raw.get("username"), name=raw.get("display_name"), email=email, avatar=(raw.get("links", {}).get("avatar") or {}).get("href"), user=raw)


class LinkedInProvider(Provider):
    name = "linkedin"
    auth_url = "https://www.linkedin.com/oauth/v2/authorization"
    token_url = "https://www.linkedin.com/oauth/v2/accessToken"
    user_url = "https://api.linkedin.com/v2/userinfo"
    scope_separator = " "
    default_scopes = ["openid", "profile", "email"]

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        return SocialiteUser(id=raw.get("sub"), nickname=None, name=raw.get("name"), email=raw.get("email"), avatar=raw.get("picture"), user=raw)


class SlackProvider(Provider):
    name = "slack"
    auth_url = "https://slack.com/openid/connect/authorize"
    token_url = "https://slack.com/api/openid.connect.token"
    user_url = "https://slack.com/api/openid.connect.userInfo"
    scope_separator = " "
    default_scopes = ["openid", "profile", "email"]

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        return SocialiteUser(id=raw.get("sub"), nickname=None, name=raw.get("name"), email=raw.get("email"), avatar=raw.get("picture"), user=raw)


class XProvider(Provider):
    """X (Twitter) OAuth 2.0: PKCE is mandatory, and the user lookup lives under ``data``. X does not return emails."""

    name = "x"
    auth_url = "https://twitter.com/i/oauth2/authorize"
    token_url = "https://api.twitter.com/2/oauth2/token"
    user_url = "https://api.twitter.com/2/users/me"
    scope_separator = " "
    default_scopes = ["users.read", "tweet.read"]
    uses_pkce = True
    token_basic_auth = True

    def user_params(self, token: str) -> dict[str, str]:
        return {"user.fields": "profile_image_url"}

    async def map_user(self, raw: dict[str, Any], token: str) -> SocialiteUser:
        data = raw.get("data", {})
        return SocialiteUser(id=data.get("id"), nickname=data.get("username"), name=data.get("name"), email=None, avatar=data.get("profile_image_url"), user=raw)


PROVIDERS: dict[str, type[Provider]] = {"github": GitHubProvider, "google": GoogleProvider, "facebook": FacebookProvider, "gitlab": GitLabProvider, "bitbucket": BitbucketProvider,
                                         "linkedin": LinkedInProvider, "linkedin-openid": LinkedInProvider, "slack": SlackProvider, "slack-openid": SlackProvider, "x": XProvider,
                                         "twitter-oauth-2": XProvider}


class SocialiteManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._custom: dict[str, Callable[[Any, dict[str, Any]], Provider]] = {}
        self.http_client: httpx.AsyncClient | None = None

    def extend(self, name: str, factory: Callable[[Any, dict[str, Any]], Provider]) -> None:
        self._custom[name] = factory

    def driver(self, name: str) -> Provider:
        config = self.app.make("config").get(f"services.{name}") or {}
        if name in self._custom:
            return self._custom[name](self.app, config)
        if name not in PROVIDERS:
            raise ValueError(f"Socialite driver [{name}] is not supported.")
        return PROVIDERS[name](self.app, config, self.http_client)

    def build_provider(self, provider_class: type[Provider], config: dict[str, Any]) -> Provider:
        return provider_class(self.app, config, self.http_client)
