"""Guards: SessionGuard (browser logins), TokenGuard (API tokens), RequestGuard (custom callback)."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import secrets
from typing import Any, Callable

from kitsune.http.context import current_request
from kitsune.http.cookies import Cookie, forget_cookie, queue_cookie

_FALLBACK_STATE: dict[str, dict[str, Any]] = {}


class Guard:
    def __init__(self, name: str, provider: Any, manager: Any) -> None:
        self.name = name
        self.provider = provider
        self.manager = manager

    # per-request state ---------------------------------------------------------------------
    def _state(self) -> dict[str, Any]:
        req = current_request()
        bag = req._guards if req is not None else _FALLBACK_STATE
        return bag.setdefault(self.name, {})

    def cached_user(self, request: Any = None) -> Any:
        req = request or current_request()
        if req is None:
            return None
        return req._guards.get(self.name, {}).get("user")

    def set_user(self, user: Any) -> "Guard":
        st = self._state()
        st["user"], st["resolved"] = user, True
        return self

    def has_user(self) -> bool:
        return self._state().get("user") is not None

    # public API ---------------------------------------------------------------------------------
    async def user(self) -> Any:
        acting = self.manager._acting_as.get(self.name)
        if acting is not None:
            return acting
        st = self._state()
        if st.get("resolved"):
            return st.get("user")
        user = await self._resolve_user()
        st["user"], st["resolved"] = user, True
        return user

    async def _resolve_user(self) -> Any:  # pragma: no cover - overridden
        return None

    async def check(self) -> bool:
        return await self.user() is not None

    async def guest(self) -> bool:
        return not await self.check()

    async def id(self) -> Any:
        user = await self.user()
        return user.get_auth_identifier() if user is not None else None

    async def validate(self, credentials: dict[str, Any]) -> bool:
        user = await self.provider.retrieve_by_credentials(credentials)
        return await self.provider.validate_credentials(user, credentials)


class SessionGuard(Guard):
    REMEMBER_MINUTES = 60 * 24 * 365 * 5

    @property
    def session_key(self) -> str:
        return f"login_{self.name}"

    @property
    def remember_cookie(self) -> str:
        return f"remember_{self.name}"

    def _session(self) -> Any:
        req = current_request()
        if req is None or not req.has_session():
            raise RuntimeError("The session guard needs a session. Is the StartSession middleware active for this route?")
        return req.session

    async def _resolve_user(self) -> Any:
        req = current_request()
        if req is None or not req.has_session():
            return None
        ident = req.session.get(self.session_key)
        if ident is not None:
            return await self.provider.retrieve_by_id(ident)
        return await self._user_from_remember_cookie(req)

    async def _user_from_remember_cookie(self, req: Any) -> Any:
        raw = req.cookies.get(self.remember_cookie)
        if not raw or "|" not in raw:
            return None
        ident, _, token = raw.partition("|")
        user = await self.provider.retrieve_by_id(ident)
        stored = getattr(user, "remember_token", None) if user is not None else None
        if not stored or not hmac.compare_digest(str(stored), token):
            return None
        req.session.put(self.session_key, user.get_auth_identifier())
        return user

    async def login(self, user: Any, remember: bool = False) -> None:
        session = self._session()
        session.put(self.session_key, user.get_auth_identifier())
        session.regenerate(destroy=True)
        session.put(f"password_hash_{self.name}", hashlib.sha256(str(user.get_auth_password()).encode()).hexdigest())
        self.set_user(user)
        if remember:
            token = secrets.token_urlsafe(40)
            user.remember_token = token
            await user.save()
            queue_cookie(Cookie(self.remember_cookie, f"{user.get_auth_identifier()}|{token}", self.REMEMBER_MINUTES))

    async def login_using_id(self, identifier: Any, remember: bool = False) -> Any:
        user = await self.provider.retrieve_by_id(identifier)
        if user is not None:
            await self.login(user, remember)
        return user

    async def attempt(self, credentials: dict[str, Any], remember: bool = False, login: bool = True) -> bool:
        user = await self.provider.retrieve_by_credentials(credentials)
        if await self.provider.validate_credentials(user, credentials):
            if login:
                await self.login(user, remember)
            return True
        return False

    async def once(self, credentials: dict[str, Any]) -> bool:
        return await self.attempt(credentials, login=False)

    async def logout(self) -> None:
        req = current_request()
        has_remember = req is not None and self.remember_cookie in req.cookies
        user = await self.user() if has_remember else None      # must be loaded to rotate its token (it may not be yet)
        if req is not None and req.has_session():
            req.session.forget(self.session_key)
        if req is not None and has_remember:
            queue_cookie(forget_cookie(self.remember_cookie))
            if user is not None and hasattr(user, "remember_token"):
                user.remember_token = secrets.token_urlsafe(40)    # invalidates the cookie on every other device too
                await user.save()
        st = self._state()
        st["user"], st["resolved"] = None, True
        self.manager._acting_as.pop(self.name, None)


class TokenGuard(Guard):
    def __init__(self, name: str, provider: Any, manager: Any, config: dict[str, Any]) -> None:
        super().__init__(name, provider, manager)
        self.input_key = config.get("input_key", "api_token")
        self.storage_key = config.get("storage_key", "api_token")
        self.hashed = bool(config.get("hash", False))

    async def _resolve_user(self) -> Any:
        req = current_request()
        if req is None:
            return None
        token = req.bearer_token() or req.query(self.input_key) or req.post(self.input_key)
        if not token:
            return None
        return await self.provider.retrieve_by_token(self.storage_key, str(token), self.hashed)

    async def logout(self) -> None:
        st = self._state()
        st["user"], st["resolved"] = None, True
        self.manager._acting_as.pop(self.name, None)


class RequestGuard(Guard):
    def __init__(self, name: str, provider: Any, manager: Any, callback: Callable[..., Any]) -> None:
        super().__init__(name, provider, manager)
        self.callback = callback

    async def _resolve_user(self) -> Any:
        req = current_request()
        out = self.callback(req)
        return await out if inspect.isawaitable(out) else out

    async def logout(self) -> None:
        st = self._state()
        st["user"], st["resolved"] = None, True
