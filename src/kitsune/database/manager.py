"""``DB``: a thin, Laravel-flavoured facade over Pyloquent's ConnectionManager."""

from __future__ import annotations

import inspect
import os
import time
from typing import Any, Callable

from pyloquent import ConnectionManager

from kitsune.support.taps import Taps


def build_connection_config(app: Any, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """Translate a Laravel-style connection config into Pyloquent's."""
    out = dict(cfg)
    driver = out.get("driver", "sqlite")
    out["driver"] = {"pgsql": "postgres", "postgresql": "postgres", "mariadb": "mysql"}.get(driver, driver)
    if "username" in out and "user" not in out:
        out["user"] = out.pop("username")
    if out["driver"] == "sqlite":
        db = app.resolve_path(out.get("database", ":memory:"))
        if db and db != ":memory:":
            os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
        out["database"] = db
    return out


class DatabaseManager:
    taps = Taps()          # (sql, bindings, milliseconds, connection name): every query, for recording tools such as Telescope and Pulse

    def __init__(self, app: Any) -> None:
        self.app = app
        self.manager = ConnectionManager()
        cfg = app.make("config").get("database", {})
        default = cfg.get("default", "sqlite")
        for name, conn in cfg.get("connections", {}).items():
            self.manager.add_connection(name, build_connection_config(app, name, conn), default=(name == default))

    async def connect(self, name: str | None = None) -> None:
        """Connect one named connection, or (with no argument) the default plus ``database.preload``.

        Other connections stay closed until asked for, so a config that lists MySQL and PostgreSQL
        next to SQLite does not require those drivers to be installed.
        """
        if name is not None:
            await self.manager.connect(name)
            self._instrument(name)
            return
        cfg = self.app.make("config").get("database", {})
        wanted = [cfg.get("default", "sqlite"), *cfg.get("preload", [])]
        for n in dict.fromkeys(wanted):
            await self.manager.connect(n)
            self._instrument(n)

    def _instrument(self, name: str) -> None:
        """Wrap a connection's query methods once, so every query (models, the builder, raw SQL) is announced to ``DatabaseManager.taps``."""
        connection = self.manager.connection(name)
        if getattr(connection, "_kitsune_tapped", False):
            return
        connection._kitsune_tapped = True

        def wrap(method_name: str) -> None:
            original = getattr(connection, method_name)

            async def timed(sql: Any, *args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                try:
                    return await original(sql, *args, **kwargs)
                finally:
                    if DatabaseManager.taps:
                        bindings = args[0] if args and isinstance(args[0], (list, tuple)) else kwargs.get("bindings")
                        await DatabaseManager.taps.emit(str(sql), list(bindings or []), (time.perf_counter() - started) * 1000, name)

            setattr(connection, method_name, timed)

        for method_name in ("execute", "fetch_all", "fetch_one", "execute_many"):
            wrap(method_name)

    async def disconnect(self) -> None:
        await self.manager.disconnect()

    def connection(self, name: str | None = None) -> Any:
        return self.manager.connection(name)

    def table(self, name: str, connection: str | None = None) -> Any:
        return self.manager.table(name, connection)

    def transaction(self, callback: Callable[..., Any] | None = None, connection: str | None = None) -> Any:
        """``async with DB.transaction():`` or ``await DB.transaction(async_fn)``."""
        if callback is None:
            return self.manager.transaction(connection)
        return self._run(callback, connection)

    async def _run(self, callback: Callable[..., Any], connection: str | None) -> Any:
        async with self.manager.transaction(connection) as conn:
            result = callback(conn) if inspect.signature(callback).parameters else callback()
            return await result if inspect.isawaitable(result) else result

    async def select(self, sql: str, bindings: list[Any] | None = None, connection: str | None = None) -> list[dict[str, Any]]:
        return await self.connection(connection).fetch_all(sql, bindings or [])

    async def select_one(self, sql: str, bindings: list[Any] | None = None, connection: str | None = None) -> dict[str, Any] | None:
        return await self.connection(connection).fetch_one(sql, bindings or [])

    async def scalar(self, sql: str, bindings: list[Any] | None = None, connection: str | None = None) -> Any:
        row = await self.select_one(sql, bindings, connection)
        return next(iter(row.values())) if row else None

    async def statement(self, sql: str, bindings: list[Any] | None = None, connection: str | None = None) -> Any:
        return await self.connection(connection).execute(sql, bindings or [])

    insert = update = delete = statement
