"""``Redis``: named asynchronous connections from ``database.redis`` (needs the ``redis`` package)."""

from __future__ import annotations

import time
from typing import Any

from kitsune.support.taps import Taps


class RedisManager:
    taps = Taps()          # (command, arguments, milliseconds, connection name): Redis commands, for recording tools such as Telescope

    def __init__(self, app: Any) -> None:
        self.app = app
        self._clients: dict[str, Any] = {}

    def connection(self, name: str | None = None) -> Any:
        cfg = self.app.make("config").get("database.redis", {})
        name = name or cfg.get("default", "default")
        if name not in self._clients:
            import redis.asyncio as aioredis

            c = cfg.get("connections", {}).get(name)
            if c is None:
                raise KeyError(f"Redis connection [{name}] is not defined.")
            client = aioredis.Redis(host=c.get("host", "127.0.0.1"), port=int(c.get("port", 6379)), db=int(c.get("db", 0)),
                                    password=c.get("password"), decode_responses=bool(c.get("decode_responses", True)))
            self._instrument(client, name)
            self._clients[name] = client
        return self._clients[name]

    @staticmethod
    def _instrument(client: Any, name: str) -> None:
        original = client.execute_command

        async def timed(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            try:
                return await original(*args, **kwargs)
            finally:
                if RedisManager.taps:
                    await RedisManager.taps.emit(str(args[0]) if args else "", [str(a) for a in args[1:]], (time.perf_counter() - started) * 1000, name)

        client.execute_command = timed

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)
        return getattr(self.connection(), item)

    async def close(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()
