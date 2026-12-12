from __future__ import annotations

from kitsune.broadcasting.channels import Channel, ChannelRegistry, PresenceChannel, PrivateChannel
from kitsune.broadcasting.hub import Hub
from kitsune.broadcasting.manager import BroadcastFake, BroadcastManager
from kitsune.foundation.provider import ServiceProvider


class BroadcastServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("broadcast", lambda c: BroadcastManager(c))
        self.app.alias("broadcast", BroadcastManager)

    def boot(self) -> None:
        cfg = self.app.make("config").get("broadcasting", {})
        if cfg.get("default", "null") == "null":
            return                                                  # no endpoint is exposed unless broadcasting is switched on
        manager = self.app.make("broadcast")
        route = self.app.make("router").websocket(cfg.get("path", "/broadcasting/socket"), manager.socket_endpoint)
        route.middleware(*cfg.get("middleware", ["web"])).name("broadcasting.socket")

    async def startup(self) -> None:
        if self.app.bound("broadcast"):
            await self.app.make("broadcast").start()

    async def shutdown(self) -> None:
        if self.app.bound("broadcast"):
            await self.app.make("broadcast").stop()


__all__ = ["BroadcastFake", "BroadcastManager", "BroadcastServiceProvider", "Channel", "ChannelRegistry", "Hub", "PresenceChannel", "PrivateChannel"]
