from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from kitsune.foundation.provider import ServiceProvider


class RecordRequests:
    """Global middleware: opens a batch for the request, records the request entry and writes everything after the response has been sent."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Any, *params: str) -> Any:
        from kitsune.telescope import _BATCH

        telescope = self.app.make("telescope")
        path = request.path()
        prefix = str(telescope.setting("path", "telescope")).strip("/")
        if not telescope.enabled() or path == prefix or path.startswith(prefix + "/") or any(_matches(path, p) for p in telescope.setting("ignore_paths", [])):
            return await next(request)
        token = telescope.begin()
        batch = _BATCH.get()
        started = time.perf_counter()
        try:
            response = await next(request)
        except BaseException:
            await telescope.finish(token)
            raise
        telescope.record("request", self._content(telescope, request, response, (time.perf_counter() - started) * 1000))
        _BATCH.reset(token)

        async def flush() -> None:                                   # after the response has been sent: debugging must not slow the request down
            marker = _BATCH.set(batch)
            await telescope.finish(marker)

        request.state.deferred = [*getattr(request.state, "deferred", []), flush]
        return response

    @staticmethod
    def _content(telescope: Any, request: Any, response: Any, milliseconds: float) -> dict[str, Any]:
        from kitsune.telescope import redact, trim

        route = request.route()
        action = route.action if route is not None else None
        name = getattr(action, "__qualname__", None) or (f"{type(action[0]).__name__ if not isinstance(action[0], type) else action[0].__name__}@{action[1]}" if isinstance(action, (tuple, list)) else None)
        headers = {k: v for k, v in request.headers.items()}
        body = ""
        raw = getattr(response, "body", b"")
        content_type = response.headers.get("content-type", "")
        if raw and ("json" in content_type or "text" in content_type):
            body = trim(raw.decode("utf-8", "replace"), 4000)
        uri = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return {"ip_address": request.ip(), "uri": uri,
                "method": request.method, "controller_action": name, "middleware": [m if isinstance(m, str) else getattr(m, "__name__", "fn") for m in (route.middleware_list if route else [])],
                "headers": redact(headers, telescope.hidden_headers), "payload": redact(request.all(), telescope.hidden_parameters), "session": {}, "response_status": response.status_code,
                "response_headers": redact({k: v for k, v in response.headers.items()}, telescope.hidden_headers), "response": body, "duration": round(milliseconds, 2)}


def _matches(path: str, pattern: str) -> bool:
    from kitsune.support.str import Str

    return Str.is_(pattern.strip("/"), path.strip("/"))


def _commands() -> list[type]:
    from kitsune.console.command import Command

    class TelescopeClear(Command):
        signature = "telescope:clear"
        description = "Delete all Telescope entries"

        async def handle(self) -> int:
            await self.app.make("telescope").storage().clear()
            self.info("Telescope entries cleared!")
            return 0

    class TelescopePrune(Command):
        signature = "telescope:prune {--hours=24 : The number of hours to retain Telescope data}"
        description = "Prune stale entries from the Telescope database"

        async def handle(self) -> int:
            import datetime as dt

            removed = await self.app.make("telescope").storage().prune(dt.datetime.now() - dt.timedelta(hours=float(self.option("hours"))))
            self.info(f"{removed} entries pruned.")
            return 0

    class TelescopePause(Command):
        signature = "telescope:pause"
        description = "Pause all Telescope watchers"

        async def handle(self) -> int:
            await self.app.make("cache").store().forever("telescope:paused", "1")
            self.info("Telescope watchers paused successfully.")
            return 0

    class TelescopeResume(Command):
        signature = "telescope:resume"
        description = "Resume all Telescope watchers"

        async def handle(self) -> int:
            await self.app.make("cache").store().forget("telescope:paused")
            self.info("Telescope watchers resumed successfully.")
            return 0

    return [TelescopeClear, TelescopePrune, TelescopePause, TelescopeResume]


class TelescopeServiceProvider(ServiceProvider):
    ignore_migrations = False

    def register(self) -> None:
        from kitsune.telescope import ALL_WATCHERS, Telescope

        config = self.app.make("config")
        for key, default in (("enabled", True), ("path", "telescope"), ("middleware", ["web"]), ("ignore_paths", []), ("migrations", True),
                             ("watchers", {name: True for name in ALL_WATCHERS})):
            if not config.has(f"telescope.{key}"):
                config.set(f"telescope.{key}", default)
        self.app.singleton("telescope", lambda c: Telescope(c))
        self.app.alias("telescope", Telescope)
        self.app.make("middleware.registry").append(RecordRequests)
        self.commands(_commands())

    def boot(self) -> None:
        from kitsune.telescope import ALL_WATCHERS
        from kitsune.telescope.dashboard import register_routes

        telescope = self.app.make("telescope")
        if not self.ignore_migrations and self.app.make("config").get("telescope.migrations", True):
            self.load_migrations_from(str(Path(__file__).parent / "migrations"))
        configured = self.app.make("config").get("telescope.watchers", {}) or {}
        self._release(telescope)
        for name, watcher_class in ALL_WATCHERS.items():
            setting = configured.get(name, False)
            if setting:
                watcher = watcher_class(telescope, setting if isinstance(setting, dict) else {})
                watcher.register()
                telescope.watchers.append(watcher)
        register_routes(self.app)

    @staticmethod
    def _release(telescope: Any) -> None:
        """The taps are process-wide, so a Telescope that is going away must stop listening."""
        for watcher in telescope.watchers:
            watcher.unregister()
        telescope.watchers = []

    async def shutdown(self) -> None:
        self._release(self.app.make("telescope"))
