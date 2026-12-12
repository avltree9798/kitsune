from __future__ import annotations

import runpy
from pathlib import Path
from typing import Any


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class ServiceProvider:
    """Register bindings in ``register()``; do work that needs other services in ``boot()``.

    ``startup()`` / ``shutdown()`` are async hooks run once at server start/stop (open and close connections here).
    The ``load_*`` / ``publishes`` / ``merge_config_from`` helpers are for packages that ship routes, views, translations,
    migrations, config and publishable assets.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    def register(self) -> None:
        pass

    def boot(self) -> None:
        pass

    async def startup(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    # -- package development ------------------------------------------------------------------------------------------------
    def merge_config_from(self, path: str, key: str) -> None:
        """Merge a package's default config (a file defining ``config = {...}``) *under* the application's own values for ``key``."""
        package_config = runpy.run_path(str(path)).get("config", {})
        config = self.app.make("config")
        config.set(key, _deep_merge(package_config, config.get(key, {}) or {}))

    def load_routes_from(self, path: str) -> None:
        runpy.run_path(str(path))

    def load_views_from(self, path: str, namespace: str) -> None:
        """Views become ``namespace::name``; the application can override them in ``resources/views/vendor/<namespace>/``."""
        self.app.make("view").add_namespace(namespace, str(path))

    def load_translations_from(self, path: str, namespace: str) -> None:
        self.app.make("translator").add_namespace(namespace, str(path))

    def load_migrations_from(self, path: str) -> None:
        if str(path) not in self.app.migration_paths:
            self.app.migration_paths.append(str(path))

    def publishes(self, paths: dict[str, str], group: str | None = None) -> None:
        """``publishes({"/pkg/config.py": "config/blog.py"}, "config")``; copied by ``shokunin vendor:publish``."""
        entry = self.app.publishable.setdefault(type(self), {})
        entry.setdefault(group or "", {}).update(paths)

    def commands(self, classes: list[Any]) -> None:
        self.app.extra_commands.extend(classes)
