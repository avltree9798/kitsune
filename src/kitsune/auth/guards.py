"""Guards: SessionGuard (browser logins), TokenGuard (API tokens), RequestGuard (custom callback)."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from kitsune.http.context import current_request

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
    @property
    def session_key(self) -> str:
        return f"login_{self.name}"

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
        return await self.provider.retrieve_by_id(ident) if ident is not None else None

    def login(self, user: Any) -> None:
        session = self._session()
        session.put(self.session_key, user.get_auth_identifier())
        session.regenerate(destroy=True)
        self.set_user(user)

    async def login_using_id(self, identifier: Any) -> Any:
        user = await self.provider.retrieve_by_id(identifier)
        if user is not None:
            self.login(user)
        return user

    async def attempt(self, credentials: dict[str, Any], login: bool = True) -> bool:
        user = await self.provider.retrieve_by_credentials(credentials)
        if await self.provider.validate_credentials(user, credentials):
            if login:
                self.login(user)
            return True
        return False

    async def once(self, credentials: dict[str, Any]) -> bool:
        return await self.attempt(credentials, login=False)

    def logout(self) -> None:
        req = current_request()
        if req is not None and req.has_session():
            req.session.forget(self.session_key)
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

    def logout(self) -> None:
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

    def logout(self) -> None:
        st = self._state()
        st["user"], st["resolved"] = None, True
