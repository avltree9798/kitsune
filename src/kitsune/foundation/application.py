"""The Application: the container at the centre of everything, and its ASGI entry point."""

from __future__ import annotations

import asyncio
import copy
import inspect
import os
from pathlib import Path
from typing import Any, Callable

from kitsune.config.defaults import DEFAULTS
from kitsune.config.repository import Repository
from kitsune.container import Container
from kitsune.foundation.provider import ServiceProvider
from kitsune.support.dotenv import load as load_dotenv
from kitsune.support.facade import Facade
from kitsune.support.helpers import import_string

VERSION = "0.1.0"

CORE_PROVIDERS = [
    "kitsune.foundation.providers.FoundationServiceProvider",
    "kitsune.events.EventServiceProvider",
    "kitsune.log.LogServiceProvider",
    "kitsune.cache.CacheServiceProvider",
    "kitsune.database.DatabaseServiceProvider",
    "kitsune.session.SessionServiceProvider",
    "kitsune.storage.StorageServiceProvider",
    "kitsune.queue.QueueServiceProvider",
    "kitsune.mail.MailServiceProvider",
    "kitsune.notifications.NotificationServiceProvider",
    "kitsune.scheduling.SchedulingServiceProvider",
    "kitsune.broadcasting.BroadcastServiceProvider",
    "kitsune.localisation.LocalisationServiceProvider",
    "kitsune.auth.AuthServiceProvider",
    "kitsune.vite.ViteServiceProvider",
    "kitsune.view.ViewServiceProvider",
    "kitsune.console.ConsoleServiceProvider",
]


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class Application(Container):
    VERSION = VERSION

    def __init__(self, base_path: str | Path) -> None:
        super().__init__()
        self._base_path = Path(base_path).resolve()
        self.providers: list[ServiceProvider] = []
        self._booted = False
        self._started = False
        self._lock: asyncio.Lock | None = None
        self.console_mode = False
        self.route_files: dict[str, Any] = {}
        self.migration_paths: list[str] = []                          # extra migration directories added by packages
        self.publishable: dict[type, dict[str, dict[str, str]]] = {}   # provider class -> group -> {source: destination}
        self.extra_commands: list[Any] = []
        self.instance("app", self)
        self.alias("app", Application)
        self.alias("app", Container)
        self.instance("config", Repository())
        self.alias("config", Repository)
        Application._current = self  # type: ignore[attr-defined]

    @classmethod
    def configure(cls, base_path: str | Path) -> "ApplicationBuilder":
        return ApplicationBuilder(cls(base_path))

    @classmethod
    def get_instance(cls) -> "Application":
        return cls._current  # type: ignore[attr-defined]

    # -- paths ----------------------------------------------------------------------------
    def base_path(self, *parts: str) -> str:
        return str(self._base_path.joinpath(*parts))

    def app_path(self, *p: str) -> str:
        return self.base_path("app", *p)

    def config_path(self, *p: str) -> str:
        return self.base_path("config", *p)

    def database_path(self, *p: str) -> str:
        return self.base_path("database", *p)

    def storage_path(self, *p: str) -> str:
        """``storage/``, or Hoshiko's persistent per-application directory when running under Hoshiko.

        A Hoshiko deployment's source is an immutable copy that a new version replaces, so logs, sessions, caches
        and uploads live in the directory Hoshiko provides (``HOSHIKO_STORAGE_DIR``) and survive upgrades.
        """
        hoshiko = os.environ.get("HOSHIKO_STORAGE_DIR")
        if hoshiko:
            return str(Path(hoshiko).joinpath(*p))
        return self.base_path("storage", *p)

    def resource_path(self, *p: str) -> str:
        return self.base_path("resources", *p)

    def public_path(self, *p: str) -> str:
        return self.base_path("public", *p)

    def bootstrap_path(self, *p: str) -> str:
        return self.base_path("bootstrap", *p)

    def resolve_path(self, path: str | None) -> str | None:
        """Resolve a possibly-relative path from config against the base path."""
        if path is None or path == ":memory:" or os.path.isabs(path):
            return path
        parts = Path(path).parts
        if parts and parts[0] == "storage":
            return self.storage_path(*parts[1:])
        return self.base_path(path)

    # -- environment ------------------------------------------------------------------------
    def environment(self, *names: str) -> str | bool:
        env = self.make("config").get("app.env", "production")
        if names:
            return env in names
        return env

    def is_local(self) -> bool:
        return self.environment("local") is True

    def is_production(self) -> bool:
        return self.environment("production") is True

    def running_unit_tests(self) -> bool:
        return self.environment("testing") is True

    def running_in_console(self) -> bool:
        return self.console_mode

    @property
    def debug(self) -> bool:
        return bool(self.make("config").get("app.debug", False))

    # -- providers ---------------------------------------------------------------------------
    def register(self, provider: ServiceProvider | type[ServiceProvider] | str) -> ServiceProvider:
        if isinstance(provider, str):
            provider = import_string(provider)
        if inspect.isclass(provider):
            existing = next((p for p in self.providers if type(p) is provider), None)
            if existing:
                return existing
            provider = provider(self)
        provider.register()
        self.providers.append(provider)
        if self._booted:
            provider.boot()
        return provider

    def boot(self) -> None:
        if self._booted:
            return
        self._booted = True
        for provider in list(self.providers):
            provider.boot()

    # -- lifecycle -----------------------------------------------------------------------------
    async def ensure_started(self) -> None:
        if self._started:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._started:
                return
            started: list[ServiceProvider] = []
            try:
                for p in self.providers:
                    await p.startup()
                    started.append(p)
            except BaseException:
                for p in reversed(started):   # undo what already started (open connections keep the process alive)
                    try:
                        await p.shutdown()
                    except Exception:
                        pass
                raise
            self._started = True

    async def shutdown(self) -> None:
        if not self._started:
            return
        for p in reversed(self.providers):
            await p.shutdown()
        self._started = False

    # -- ASGI --------------------------------------------------------------------------------------
    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    try:
                        await self.ensure_started()
                    except Exception as exc:
                        await send({"type": "lifespan.startup.failed", "message": str(exc)})
                        return
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await self.shutdown()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        elif kind == "http":
            from kitsune.http.request import Request

            await self.ensure_started()
            scope["app"] = self
            receive = LimitedReceive(receive, int(self.make("config").get("app.max_request_size", 16 * 1024 * 1024)))
            request = Request(scope, receive, send)
            try:
                declared = request.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > receive._limit:         # refuse before reading a single byte
                    from kitsune.http.exceptions import HttpException

                    raise HttpException(413, "Payload Too Large")
                await request.parse()
            except Exception as exc:                  # malformed or oversized body: render it like any other error
                response = await self.make("exception.handler").render_exception(request, exc)
            else:
                response = await self.make("kernel").handle(request)
            await response(scope, receive, send)
            await self.make("kernel").terminate(request, response)
        elif kind == "websocket":
            await self.ensure_started()
            scope["app"] = self
            await self.make("kernel").handle_websocket(scope, receive, send)


class LimitedReceive:
    """Wraps ASGI ``receive`` and refuses request bodies larger than ``limit`` bytes (413), whether declared or streamed."""

    def __init__(self, receive: Callable, limit: int) -> None:
        self._receive, self._limit, self._seen = receive, limit, 0

    async def __call__(self) -> dict:
        message = await self._receive()
        if message["type"] == "http.request":
            self._seen += len(message.get("body", b""))
            if self._seen > self._limit:
                from kitsune.http.exceptions import HttpException

                raise HttpException(413, "Payload Too Large")
        return message


def _export_hoshiko_env() -> None:
    """Under Hoshiko, expose the app's text ``vars`` and secrets to ``env()`` as environment variables.

    Hoshiko hands vars and secrets (``hoshiko secret put APP_KEY``, ``.dev.vars``) to the application on its
    ``env`` object, while Kitsune's config reads ``os.environ``. Real environment variables still win, and
    these win over ``.env`` the same way real ones do.
    """
    if not os.environ.get("HOSHIKO_STORAGE_DIR"):
        return
    try:
        from hoshiko import get_env

        env = get_env()
    except (ImportError, RuntimeError):
        return
    for name, val in vars(env).items():
        if isinstance(val, str):
            os.environ.setdefault(name, val)


class ApplicationBuilder:
    """Laravel 11's fluent bootstrapping: ``Application.configure(...).with_routing(...).create()``."""

    def __init__(self, app: Application) -> None:
        self.app = app
        self._providers: list[Any] = []
        self._routing: dict[str, Any] = {}
        self._middleware_cb: list[Callable[[Any], Any]] = []
        self._exceptions_cb: list[Callable[[Any], Any]] = []
        self._commands: list[Any] = []
        self._config_overrides: dict[str, Any] = {}

    def with_providers(self, providers: list[Any]) -> "ApplicationBuilder":
        self._providers.extend(providers)
        return self

    def with_routing(self, web: str | None = None, api: str | None = None, commands: str | None = None,
                     health: str | None = None, api_prefix: str = "api") -> "ApplicationBuilder":
        self._routing = {"web": web, "api": api, "commands": commands, "health": health, "api_prefix": api_prefix}
        return self

    def with_middleware(self, callback: Callable[[Any], Any]) -> "ApplicationBuilder":
        self._middleware_cb.append(callback)
        return self

    def with_exceptions(self, callback: Callable[[Any], Any]) -> "ApplicationBuilder":
        self._exceptions_cb.append(callback)
        return self

    def with_commands(self, commands: list[Any]) -> "ApplicationBuilder":
        self._commands.extend(commands)
        return self

    def with_config(self, overrides: dict[str, Any]) -> "ApplicationBuilder":
        """Dot-notation config overrides applied after the config files load (handy in tests)."""
        self._config_overrides.update(overrides)
        return self

    def create(self) -> Application:
        app = self.app
        base = Path(app.base_path())
        _export_hoshiko_env()
        load_dotenv(base / ".env")
        env_name = os.environ.get("APP_ENV")
        if env_name and (base / f".env.{env_name}").is_file():
            load_dotenv(base / f".env.{env_name}", override=True)

        config: Repository = app.make("config")
        config.items = copy.deepcopy(DEFAULTS)          # nested dicts too: one application must never edit another's defaults
        files = Repository()
        files.load_directory(app.config_path())
        for key, val in files.items.items():
            config.items[key] = _deep_merge(config.items.get(key, {}), val)
        for key, val in self._config_overrides.items():
            config.set(key, val)

        Facade.set_facade_application(app)
        app.route_files = dict(self._routing)
        app.instance("_builder.middleware", self._middleware_cb)
        app.instance("_builder.exceptions", self._exceptions_cb)
        app.instance("_builder.commands", self._commands)

        for provider in CORE_PROVIDERS:
            app.register(provider)
        for provider in self._providers:
            app.register(provider)
        for provider in config.get("app.providers", []) or []:
            app.register(provider)
        app.boot()
        return app
