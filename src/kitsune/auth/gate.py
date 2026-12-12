"""Authorisation: abilities and policies (Laravel's ``Gate``)."""

from __future__ import annotations

import importlib
import inspect
from typing import Any, Callable

from kitsune.http.exceptions import AuthorisationException
from kitsune.support.str import Str


class GateResponse:
    def __init__(self, allowed: bool, message: str | None = None) -> None:
        self.allowed = allowed
        self.message = message

    @classmethod
    def allow(cls, message: str | None = None) -> "GateResponse":
        return cls(True, message)

    @classmethod
    def deny(cls, message: str | None = None) -> "GateResponse":
        return cls(False, message)

    def __bool__(self) -> bool:
        return self.allowed


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


class Gate:
    def __init__(self, app: Any, user: Any = None, shared: dict[str, Any] | None = None) -> None:
        self.app = app
        self._fixed_user = user
        s = shared if shared is not None else {"abilities": {}, "policies": {}, "before": [], "after": []}
        self._s = s

    # -- definition ------------------------------------------------------------------------------
    def define(self, ability: str, callback: Callable[..., Any]) -> "Gate":
        self._s["abilities"][ability] = callback
        return self

    def policy(self, model: type, policy: type) -> "Gate":
        self._s["policies"][model] = policy
        return self

    def before(self, callback: Callable[..., Any]) -> "Gate":
        self._s["before"].append(callback)
        return self

    def after(self, callback: Callable[..., Any]) -> "Gate":
        self._s["after"].append(callback)
        return self

    def for_user(self, user: Any) -> "Gate":
        return Gate(self.app, user, self._s)

    def has(self, ability: str) -> bool:
        return ability in self._s["abilities"]

    # -- evaluation ----------------------------------------------------------------------------------
    async def _user(self) -> Any:
        if self._fixed_user is not None:
            return self._fixed_user
        return await self.app.make("auth").guard().user()

    def _policy_for(self, arg: Any) -> Any:
        cls = arg if inspect.isclass(arg) else type(arg)
        for base in cls.__mro__:
            if base in self._s["policies"]:
                return self.app.make(self._s["policies"][base])
        discovered = self._discover_policy(cls)
        return self.app.make(discovered) if discovered is not None else None

    def _discover_policy(self, model_cls: type) -> type | None:
        """Laravel's naming convention: ``Post`` -> ``app.policies.post_policy.PostPolicy`` (cached)."""
        cache: dict[type, type | None] = self._s.setdefault("discovered", {})
        if model_cls in cache:
            return cache[model_cls]
        package = self.app.make("config").get("auth.policies_package", "app.policies")
        module_name = f"{package}.{Str.snake(model_cls.__name__)}_policy"
        found: type | None = None
        try:
            found = getattr(importlib.import_module(module_name), f"{model_cls.__name__}Policy", None)
        except ModuleNotFoundError as exc:
            if exc.name not in (module_name, package, package.split(".")[0]):
                raise  # a policy module exists but one of *its* imports is broken: surface it
        cache[model_cls] = found
        return found

    async def inspect(self, ability: str, *arguments: Any) -> GateResponse:
        user = await self._user()
        for cb in self._s["before"]:
            result = await _maybe(cb(user, ability, *arguments))
            if result is not None:
                return self._wrap(result)

        result: Any = None
        callback = self._s["abilities"].get(ability)
        if callback is not None:
            result = await self._invoke(callback, user, arguments)
        elif arguments and (policy := self._policy_for(arguments[0])) is not None:
            method = getattr(policy, Str.snake(ability), None)
            if hasattr(policy, "before"):
                pre = await _maybe(policy.before(user, ability))
                if pre is not None:
                    return self._wrap(pre)
            if method is not None:
                args = arguments
                if inspect.isclass(arguments[0]):
                    # class-level ability such as ``create(user)``: don't pass the class if the method doesn't take it
                    takes = len(inspect.signature(method).parameters)
                    args = arguments if takes >= 1 + len(arguments) else ()
                result = await self._invoke(method, user, args)
        resp = self._wrap(result)
        for cb in self._s["after"]:
            out = await _maybe(cb(user, ability, resp.allowed, arguments))
            if out is not None:
                resp = self._wrap(out)
        return resp

    async def _invoke(self, fn: Callable[..., Any], user: Any, args: tuple[Any, ...]) -> Any:
        if user is None:
            params = list(inspect.signature(fn).parameters.values())
            if not params or params[0].default is inspect.Parameter.empty:
                return False  # guests are denied unless the user argument is optional
        return await _maybe(fn(user, *args))

    @staticmethod
    def _wrap(result: Any) -> GateResponse:
        if isinstance(result, GateResponse):
            return result
        return GateResponse(bool(result))

    async def allows(self, ability: str, *arguments: Any) -> bool:
        return (await self.inspect(ability, *arguments)).allowed

    async def denies(self, ability: str, *arguments: Any) -> bool:
        return not await self.allows(ability, *arguments)

    async def check(self, abilities: list[str] | str, *arguments: Any) -> bool:
        for a in ([abilities] if isinstance(abilities, str) else abilities):
            if not await self.allows(a, *arguments):
                return False
        return True

    async def any(self, abilities: list[str], *arguments: Any) -> bool:
        for a in abilities:
            if await self.allows(a, *arguments):
                return True
        return False

    async def none(self, abilities: list[str], *arguments: Any) -> bool:
        return not await self.any(abilities, *arguments)

    async def authorise(self, ability: str, *arguments: Any) -> GateResponse:
        resp = await self.inspect(ability, *arguments)
        if not resp.allowed:
            raise AuthorisationException(resp.message or "This action is unauthorised.")
        return resp

    @staticmethod
    def allow(message: str | None = None) -> GateResponse:
        return GateResponse.allow(message)

    @staticmethod
    def deny(message: str | None = None) -> GateResponse:
        return GateResponse.deny(message)
