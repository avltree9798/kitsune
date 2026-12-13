from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from kitsune.foundation.provider import ServiceProvider
from kitsune.reverb import protocol
from kitsune.reverb.server import RedisScaler, Reverb, ReverbApp

DEFAULTS: dict[str, Any] = {
    "servers": {"reverb": {"host": "0.0.0.0", "port": 8080, "scaling": {"enabled": False, "channel": "reverb", "connection": "default"}}},
    "apps": [],
    "auth": {"path": "/broadcasting/auth", "user_path": "/broadcasting/user-auth", "middleware": ["web"], "guards": [None]},
}


def build_apps(configured: list[dict[str, Any]]) -> list[ReverbApp]:
    return [ReverbApp(str(a["app_id"]), str(a["key"]), str(a["secret"]), list(a.get("allowed_origins", ["*"])), int(a.get("ping_interval", 60)), int(a.get("activity_timeout", 30)),
                      int(a.get("max_message_size", 10_000)), a.get("max_connections"), bool(a.get("client_events", True)), bool(a.get("enabled", True))) for a in configured]


def _commands() -> list[type]:
    from kitsune.console.command import Command

    class ReverbStart(Command):
        signature = "reverb:start {--host= : The host to listen on} {--port= : The port to listen on} {--debug : Log every frame}"
        description = "Start the Reverb WebSocket server"
        boots_services = False
        own_loop = True

        def handle(self) -> int:  # type: ignore[override]
            import uvicorn

            config = self.app.make("config")
            server_config = config.get("reverb.servers.reverb", {})
            host, port = self.option("host") or server_config.get("host", "0.0.0.0"), int(self.option("port") or server_config.get("port", 8080))
            reverb = self.app.make("reverb")
            if not reverb.apps:
                self.error("No applications are configured: add at least one to reverb.apps.")
                return 1
            uvicorn_server = uvicorn.Server(uvicorn.Config(reverb.asgi, host=host, port=port, log_level="debug" if self.option("debug") else "warning", lifespan="on"))

            async def serve() -> None:
                await self.app.ensure_started()
                started, cache = time.time(), self.app.make("cache").store()
                self.info(f"Starting server on {host}:{port}.")

                async def watch_restart() -> None:
                    while True:
                        await asyncio.sleep(float(config.get("reverb.restart_check_interval", 5)))
                        stamp = await cache.get("reverb:restart")
                        if stamp is not None and float(stamp) > started:
                            uvicorn_server.should_exit = True
                            return

                watcher = asyncio.ensure_future(watch_restart())
                try:
                    await uvicorn_server.serve()
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                    await self.app.shutdown()

            asyncio.run(serve())
            return 0

    class ReverbRestart(Command):
        signature = "reverb:restart"
        description = "Gracefully restart the Reverb server so a process supervisor can start it again"

        async def handle(self) -> int:
            await self.app.make("cache").store().forever("reverb:restart", str(time.time()))
            self.info("Broadcasting Reverb restart signal.")
            return 0

    return [ReverbStart, ReverbRestart]


class ReverbServiceProvider(ServiceProvider):
    def register(self) -> None:
        config = self.app.make("config")
        for key, default in DEFAULTS.items():
            if not config.has(f"reverb.{key}"):
                config.set(f"reverb.{key}", json.loads(json.dumps(default)))
        self.app.singleton("reverb", self._make_server)
        self.app.alias("reverb", Reverb)
        self.commands(_commands())

    def _make_server(self, container: Any) -> Reverb:
        config = container.make("config")
        scaling = config.get("reverb.servers.reverb.scaling", {}) or {}
        scaler = None
        if scaling.get("enabled"):
            redis = container.make("redis").connection(scaling.get("connection", "default"))
            scaler = RedisScaler(redis, scaling.get("channel", "reverb"))
        return Reverb(build_apps(config.get("reverb.apps", [])), scaler, float(config.get("reverb.request_timeout", 1.0)))

    def boot(self) -> None:
        config = self.app.make("config")
        auth = config.get("reverb.auth", {})
        router, controller = self.app.make("router"), AuthController(self.app)
        with router.middleware(*list(auth.get("middleware", ["web"]))):
            router.post(auth.get("path", "/broadcasting/auth"), controller.channel).name("reverb.auth")
            router.post(auth.get("user_path", "/broadcasting/user-auth"), controller.user).name("reverb.user-auth")


class AuthController:
    """What Laravel Echo calls to learn whether this user may join a private or presence channel (and what to show other members)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def _signing_app(self) -> ReverbApp:
        configured = build_apps(self.app.make("config").get("reverb.apps", []))
        if not configured:
            from kitsune.http.exceptions import HttpException

            raise HttpException(500, "Reverb has no application configured.")
        return configured[0]

    async def _user(self, request: Any) -> Any:
        for guard in self.app.make("config").get("reverb.auth.guards", [None]):
            user = await request.user(guard)
            if user is not None:
                return user
        return None

    async def channel(self, request: Any) -> Any:
        from kitsune.http.exceptions import AuthorisationException, HttpException

        socket_id, name = request.input("socket_id"), request.input("channel_name")
        if not isinstance(socket_id, str) or not protocol.valid_channel_name(name) or not protocol.is_private(name):
            raise HttpException(422, "A socket_id and a private or presence channel_name are required.")
        user = await self._user(request)
        result = await self.app.make("broadcast").registry.authorise(name, user)
        if not result:
            raise AuthorisationException("This action is unauthorised.")
        signer = self._signing_app()
        if not protocol.is_presence(name):
            return {"auth": protocol.channel_auth(signer.key, signer.secret, socket_id, name)}
        member = {"user_id": str(user.get_key()), "user_info": result if isinstance(result, dict) else {}}
        channel_data = json.dumps(member, separators=(",", ":"))
        return {"auth": protocol.channel_auth(signer.key, signer.secret, socket_id, name, channel_data), "channel_data": channel_data}

    async def user(self, request: Any) -> Any:
        from kitsune.http.exceptions import AuthorisationException, HttpException

        socket_id = request.input("socket_id")
        if not isinstance(socket_id, str):
            raise HttpException(422, "A socket_id is required.")
        user = await self._user(request)
        if user is None:
            raise AuthorisationException("This action is unauthorised.")
        signer = self._signing_app()
        user_data = json.dumps({"id": str(user.get_key()), "user_info": {"name": getattr(user, "name", None)}}, separators=(",", ":"))
        return {"auth": protocol.user_auth(signer.key, signer.secret, socket_id, user_data), "user_data": user_data}
