"""Pennant: feature flags.

``Feature.define("new-checkout", lambda user: user.is_beta)``; ``if await Feature.active("new-checkout"): ...``; ``await Feature.for_(team).activate("x")``.
Resolved values are stored (array or ``features`` table) per scope, so a flag keeps answering the same way for the same user. Rich values work too:
``Feature.define("plan", lambda user: "pro")`` then ``await Feature.value("plan")``.
"""

from __future__ import annotations

import inspect
import json
import re
from typing import Any, Callable

from kitsune.foundation.provider import ServiceProvider

NULL_SCOPE = "__kitsune_null"
EVERYONE = "__kitsune_everyone"


def _kebab(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()


async def _maybe(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def scope_key(scope: Any) -> str:
    """The stable string a scope is stored under: ``None`` -> a sentinel, models -> ``Class|id``, anything with ``feature_scope_identifier``, else ``str()``."""
    if scope is None:
        return NULL_SCOPE
    if hasattr(scope, "to_feature_identifier"):
        return str(scope.to_feature_identifier())
    if hasattr(scope, "get_key"):
        return f"{type(scope).__module__}:{type(scope).__qualname__}|{scope.get_key()}"
    if isinstance(scope, (str, int, float, bool)):
        return str(scope)
    raise TypeError(f"Cannot use {type(scope).__name__} as a feature scope: give it a to_feature_identifier() method.")


class ArrayStore:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}

    async def get(self, name: str, scope: str) -> tuple[bool, Any]:
        raw = self.items.get((name, scope))
        return (False, None) if raw is None else (True, json.loads(raw))

    async def set(self, name: str, scope: str, value: Any) -> None:
        self.items[(name, scope)] = json.dumps(value, default=str)

    async def delete(self, name: str, scope: str) -> None:
        self.items.pop((name, scope), None)

    async def purge(self, names: list[str] | None) -> None:
        for key in [k for k in self.items if names is None or k[0] in names]:
            del self.items[key]


class DatabaseStore:
    def __init__(self, app: Any, table: str = "features", connection: str | None = None) -> None:
        self.app, self.table, self.connection = app, table, connection

    def _q(self) -> Any:
        return self.app.make("db").table(self.table, self.connection)

    async def get(self, name: str, scope: str) -> tuple[bool, Any]:
        row = await self._q().where("name", name).where("scope", scope).first()
        return (False, None) if row is None else (True, json.loads(row["value"]))

    async def set(self, name: str, scope: str, value: Any) -> None:
        import datetime as dt

        encoded, now = json.dumps(value, default=str), dt.datetime.now().replace(microsecond=0)
        if await self._q().where("name", name).where("scope", scope).update({"value": encoded, "updated_at": now}) == 0:
            await self._q().insert({"name": name, "scope": scope, "value": encoded, "created_at": now, "updated_at": now})

    async def delete(self, name: str, scope: str) -> None:
        await self._q().where("name", name).where("scope", scope).delete()

    async def purge(self, names: list[str] | None) -> None:
        query = self._q()
        if names is not None:
            query = query.where_in("name", names)
        else:
            query = query.where("id", ">", 0)
        await query.delete()


class FeatureManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._definitions: dict[str, Callable[..., Any]] = {}
        self._stores: dict[str, Any] = {}
        self._cache: dict[tuple[str, str, str], Any] = {}
        self._default_store: str | None = None
        self._scope_resolver: Callable[[], Any] | None = None

    # -- definitions -----------------------------------------------------------------------------------------------------------------
    def define(self, name: Any, resolver: Any = None) -> None:
        """``define("name", fn)``; or ``define(FeatureClass)`` where the class has ``resolve(scope)`` and optionally ``name``."""
        if resolver is None:
            instance = name() if inspect.isclass(name) else name
            feature_name = getattr(instance, "name", None) or _kebab(type(instance).__name__)
            self._definitions[feature_name] = instance.resolve
            return
        if not callable(resolver):
            self._definitions[name] = lambda scope, _v=resolver: _v
        elif _arity(resolver):
            self._definitions[name] = resolver
        else:
            self._definitions[name] = lambda scope, _r=resolver: _r()

    def defined(self) -> list[str]:
        return sorted(self._definitions)

    def resolve_scope_using(self, resolver: Callable[[], Any]) -> None:
        self._scope_resolver = resolver

    # -- stores --------------------------------------------------------------------------------------------------------------------
    def store(self, name: str | None = None) -> Any:
        name = name or self._default_store or self.app.make("config").get("pennant.default", "array")
        if name not in self._stores:
            driver = (self.app.make("config").get(f"pennant.stores.{name}") or {}).get("driver", name)
            if driver == "array":
                self._stores[name] = ArrayStore()
            elif driver == "database":
                cfg = self.app.make("config").get(f"pennant.stores.{name}") or {}
                self._stores[name] = DatabaseStore(self.app, cfg.get("table", "features"), cfg.get("connection"))
            else:
                raise ValueError(f"Pennant store [{name}] is not defined.")
        return self._stores[name]

    def use_store(self, name: str) -> "FeatureManager":
        self._default_store = name
        return self

    # -- scoping -------------------------------------------------------------------------------------------------------------------
    async def default_scope(self) -> Any:
        if self._scope_resolver is not None:
            return await _maybe(self._scope_resolver())
        return await self.app.make("auth").guard().user()

    def for_(self, *scopes: Any) -> "PendingFeatureInteraction":
        return PendingFeatureInteraction(self, list(scopes) if scopes else None)

    def for_everyone(self) -> "PendingFeatureInteraction":
        return PendingFeatureInteraction(self, [EVERYONE], everyone=True)

    # -- the default-scope shortcuts -----------------------------------------------------------------------------------------------
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name not in PendingFeatureInteraction.API:
            raise AttributeError(name)
        return getattr(PendingFeatureInteraction(self, None), name)

    # -- resolution ----------------------------------------------------------------------------------------------------------------
    async def resolve_value(self, name: str, scope: Any) -> Any:
        key = scope if scope == EVERYONE else scope_key(scope)
        store = self.store()
        cached = self._cache.get((id(store), name, key))
        if cached is not None:
            return cached[0]
        found, value = await store.get(name, key)
        if not found and key != EVERYONE:
            found, value = await store.get(name, EVERYONE)
        if not found:
            if name not in self._definitions:
                return False
            value = await _maybe(self._definitions[name](scope))
            await store.set(name, key, value)
        self._cache[(id(store), name, key)] = (value,)
        return value

    def flush_cache(self) -> None:
        self._cache.clear()


def _arity(fn: Callable[..., Any]) -> bool:
    try:
        return len([p for p in inspect.signature(fn).parameters.values() if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) > 0
    except (TypeError, ValueError):
        return True


class PendingFeatureInteraction:
    API = {"active", "inactive", "all_are_active", "some_are_active", "all_are_inactive", "some_are_inactive", "value", "values", "all", "activate", "deactivate", "forget",
           "when", "unless", "load", "purge", "defined"}

    def __init__(self, manager: FeatureManager, scopes: list[Any] | None, everyone: bool = False) -> None:
        self.manager, self.scopes, self.everyone = manager, scopes, everyone

    async def _scopes(self) -> list[Any]:
        return self.scopes if self.scopes is not None else [await self.manager.default_scope()]

    @staticmethod
    def _names(names: Any) -> list[str]:
        if isinstance(names, str):
            return [names]
        return [n for item in names for n in PendingFeatureInteraction._names(item)]

    async def value(self, name: str) -> Any:
        return await self.manager.resolve_value(name, (await self._scopes())[0])

    async def values(self, names: list[str]) -> dict[str, Any]:
        return {n: await self.value(n) for n in names}

    async def all(self) -> dict[str, Any]:
        return await self.values(self.manager.defined())

    async def load(self, names: Any = None) -> dict[str, Any]:
        return await self.values(self._names(names) if names else self.manager.defined())

    async def _states(self, names: Any) -> list[bool]:
        out = []
        for scope in await self._scopes():
            for name in self._names(names):
                out.append(await self.manager.resolve_value(name, scope) is not False)
        return out

    async def active(self, *names: str) -> bool:
        return all(await self._states(list(names)))

    all_are_active = active

    async def some_are_active(self, names: list[str]) -> bool:
        return any(await self._states(names))

    async def inactive(self, *names: str) -> bool:
        return not any(await self._states(list(names)))

    all_are_inactive = inactive

    async def some_are_inactive(self, names: list[str]) -> bool:
        return not all(await self._states(names))

    async def when(self, name: str, on_active: Callable[..., Any], on_inactive: Callable[..., Any] | None = None) -> Any:
        value = await self.value(name)
        if value is not False:
            return await _maybe(on_active(value))
        return await _maybe(on_inactive()) if on_inactive else None

    async def unless(self, name: str, on_inactive: Callable[..., Any], on_active: Callable[..., Any] | None = None) -> Any:
        return await self.when(name, on_active or (lambda *_: None), on_inactive)

    async def activate(self, names: Any, value: Any = True) -> None:
        await self._write(self._names(names), value)

    async def deactivate(self, names: Any) -> None:
        await self._write(self._names(names), False)

    async def _write(self, names: list[str], value: Any) -> None:
        store = self.manager.store()
        if self.everyone:
            await store.purge(names)                     # "everyone" replaces whatever was resolved or stored for individual scopes
        for scope in await self._scopes():
            key = EVERYONE if self.everyone else scope_key(scope)
            for name in names:
                await store.set(name, key, value)
        self.manager.flush_cache()

    async def forget(self, names: Any) -> None:
        store = self.manager.store()
        for scope in await self._scopes():
            for name in self._names(names):
                await store.delete(name, EVERYONE if self.everyone else scope_key(scope))
        self.manager.flush_cache()

    async def purge(self, *names: str) -> None:
        await self.manager.store().purge(list(names) or None)
        self.manager.flush_cache()

    def defined(self) -> list[str]:
        return self.manager.defined()


class EnsureFeaturesAreActive:
    """``features:new-api,beta``: answers 400 (Laravel: 400) unless every named feature is active for the default scope."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Any, *features: str) -> Any:
        from kitsune.http.exceptions import HttpException

        if not await self.app.make("feature").active(*features):
            raise HttpException(400, "Feature is not active.")
        return await next(request)


def _commands() -> list[type]:
    from kitsune.console.command import Command

    class PennantPurge(Command):
        signature = "pennant:purge {features?* : The features to purge (all when omitted)} {--except=* : Purge everything except these}"
        description = "Purge features from storage"

        async def handle(self) -> int:
            manager = self.app.make("feature")
            names = list(self.argument("features") or [])
            if self.option("except"):
                names = [n for n in manager.defined() if n not in self.option("except")]
            await manager.purge(*names)
            self.info("Purged " + (", ".join(names) if names else "all features") + " successfully.")
            return 0

    return [PennantPurge]


class PennantServiceProvider(ServiceProvider):
    ignore_migrations = False

    def register(self) -> None:
        config = self.app.make("config")
        if not config.has("pennant.default"):
            config.set("pennant.default", "database" if config.get("pennant.database", False) else "array")
        self.app.singleton("feature", lambda c: FeatureManager(c))
        self.app.alias("feature", FeatureManager)
        self.app.make("middleware.registry").alias({"features": EnsureFeaturesAreActive})
        self.commands(_commands())

    def boot(self) -> None:
        from pathlib import Path

        if not self.ignore_migrations and self.app.make("config").get("pennant.migrations", True):
            self.load_migrations_from(str(Path(__file__).parent / "migrations"))
