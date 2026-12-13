"""BroadcastManager: publishes events to channels (memory / log / null / redis) and serves the socket endpoint."""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any, Callable

from kitsune.broadcasting.channels import (
    ChannelRegistry, channel_kind, event_channels, event_name, event_payload, valid_channel_name,
)
from kitsune.broadcasting.hub import Hub
from kitsune.http.response import dumps
from kitsune.http.websocket import WebSocket

MAX_SUBSCRIPTIONS = 100
MAX_WHISPER_BYTES = 10_000
REDIS_CHANNEL = "kitsune:broadcast"


class BroadcastManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.hub = Hub()
        self.registry = ChannelRegistry()
        self._redis: Any = None
        self._listener: asyncio.Task[None] | None = None

    # -- configuration ----------------------------------------------------------------------------------------------------
    @property
    def config(self) -> dict[str, Any]:
        return self.app.make("config").get("broadcasting", {})

    def driver_name(self) -> str:
        return self.config.get("default", "null")

    def channel(self, pattern: str, callback: Callable[..., Any] | None = None) -> Any:
        """``Broadcast.channel("private-orders.{id}", cb)`` or as a decorator."""
        if callback is None:
            def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
                self.registry.register(pattern, fn)
                return fn
            return deco
        self.registry.register(pattern, callback)
        return callback

    # -- publishing ------------------------------------------------------------------------------------------------------------
    async def send(self, channel: str | list[str], event: str, data: Any, exclude: str | None = None) -> None:
        driver = self.driver_name()
        for name in ([channel] if isinstance(channel, str) else channel):
            payload = {"channel": name, "event": event, "data": json.loads(dumps(data)), "exclude": exclude}
            if driver == "memory":
                await self._local(payload)
            elif driver == "log":
                self.app.make("log").info(f"Broadcast [{name}] {event}", {"data": payload["data"]})
            elif driver == "redis":
                await (await self._client()).publish(REDIS_CHANNEL, json.dumps(payload))
            elif driver in ("reverb", "pusher"):
                await self.pusher(driver).trigger(name, event, payload["data"], exclude)
            # "null": drop

    def pusher(self, driver: str | None = None) -> Any:
        """The HTTP client for Reverb or Pusher, from ``broadcasting.connections.<driver>`` (app_id, key, secret, host, port, scheme)."""
        from kitsune.reverb.client import PusherClient

        cfg = self.config.get("connections", {}).get(driver or self.driver_name(), {})
        return PusherClient(str(cfg.get("app_id", "")), str(cfg.get("key", "")), str(cfg.get("secret", "")), cfg.get("host", "127.0.0.1"), int(cfg.get("port", 8080)),
                            cfg.get("scheme", "http"), float(cfg.get("timeout", 10)))

    async def broadcast_event(self, event: Any) -> None:
        """Called by the dispatcher for events with ``should_broadcast = True``."""
        names = event_channels(event)
        if names:
            await self.send(names, event_name(event), event_payload(event))

    async def _local(self, payload: dict[str, Any]) -> None:
        await self.hub.deliver(payload["channel"], {"channel": payload["channel"], "event": payload["event"], "data": payload["data"]}, payload.get("exclude"))

    # -- redis fan-out ------------------------------------------------------------------------------------------------------------
    async def _client(self) -> Any:
        if self._redis is None:
            import redis.asyncio as aioredis

            cfg = self.config.get("connections", {}).get("redis", {})
            self._redis = aioredis.Redis(host=cfg.get("host", "127.0.0.1"), port=cfg.get("port", 6379), db=cfg.get("db", 0),
                                         password=cfg.get("password"), decode_responses=True)
        return self._redis

    async def start(self) -> None:
        if self.driver_name() == "redis" and self._listener is None:
            pubsub = (await self._client()).pubsub()
            await pubsub.subscribe(REDIS_CHANNEL)
            ready = asyncio.Event()

            async def listen() -> None:
                ready.set()
                while True:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if message and message.get("type") == "message":
                        try:
                            await self._local(json.loads(message["data"]))
                        except Exception:
                            continue

            self._listener = asyncio.ensure_future(listen())
            await ready.wait()

    async def stop(self) -> None:
        if self._listener:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
            self._listener = None
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None

    # -- presence membership (in the cache, so it is shared between processes when the cache is) ----------------------------------------------
    def _cache(self) -> Any:
        return self.app.make("cache").store()

    async def _members(self, channel: str) -> dict[str, dict[str, Any]]:
        return await self._cache().get(f"presence:{channel}", {})

    async def _update_members(self, channel: str, change: Callable[[dict[str, dict[str, Any]]], None]) -> None:
        async with self._cache().lock(f"presence-lock:{channel}", 10):
            members = await self._members(channel)
            change(members)
            await self._cache().put(f"presence:{channel}", members, 86400)

    # -- the socket endpoint ------------------------------------------------------------------------------------------------------------------
    def origin_allowed(self, ws: WebSocket) -> bool:
        """Cross-Site WebSocket Hijacking guard: a browser-supplied ``Origin`` must be this host or an allowed origin."""
        origin = ws.headers.get("origin")
        if not origin:
            return True                                        # not a browser (CLI client, server-side): no ambient cookies to abuse
        allowed = self.config.get("allowed_origins", []) or []
        if "*" in allowed or origin in allowed:
            return True
        from urllib.parse import urlparse

        return urlparse(origin).netloc.lower() == (ws.headers.get("host") or "").lower()

    async def socket_endpoint(self, ws: WebSocket) -> None:
        if not self.origin_allowed(ws):
            await ws.close(1008, "Origin not allowed")
            return
        user = None
        for guard in self.config.get("guards", [None]):
            user = await ws.user(guard)
            if user is not None:
                break
        await ws.accept()
        socket_id = secrets.token_hex(8)
        self.hub.add(socket_id, ws)
        await ws.send_json({"event": "connected", "socket_id": socket_id})
        try:
            async for message in ws.iter_json():
                await self._handle_message(ws, socket_id, user, message)
        except json.JSONDecodeError:
            await ws.send_json({"event": "error", "message": "Messages must be JSON."})
            await ws.close(1003)
        finally:
            for channel in self.hub.remove(socket_id):
                await self._left(channel, socket_id)

    async def _handle_message(self, ws: WebSocket, socket_id: str, user: Any, message: Any) -> None:
        async def error(text: str, channel: Any = None) -> None:
            await ws.send_json({"event": "error", "channel": channel if isinstance(channel, str) else None, "message": text})

        if not isinstance(message, dict) or not isinstance(message.get("action"), str):
            return await error("Invalid message.")
        action, channel = message["action"], message.get("channel")
        if action == "ping":
            return await ws.send_json({"event": "pong"})
        if not valid_channel_name(channel):
            return await error("Invalid channel name.", channel)
        subscribed = channel in {c for c, ids in self.hub.subscriptions.items() if socket_id in ids}
        if action == "subscribe":
            if subscribed:
                return await ws.send_json({"event": "subscribed", "channel": channel})
            if sum(1 for ids in self.hub.subscriptions.values() if socket_id in ids) >= MAX_SUBSCRIPTIONS:
                return await error("Too many subscriptions.", channel)
            result = await self.registry.authorise(channel, user)
            if not result:
                return await error("Forbidden", channel)
            self.hub.subscribe(socket_id, channel)
            await ws.send_json({"event": "subscribed", "channel": channel})
            if channel_kind(channel) == "presence":
                await self._joined(channel, socket_id, ws, result if isinstance(result, dict) else {"id": getattr(user, "id", None)})
        elif action == "unsubscribe":
            self.hub.unsubscribe(socket_id, channel)
            if subscribed:
                await self._left(channel, socket_id)
            await ws.send_json({"event": "unsubscribed", "channel": channel})
        elif action == "whisper":
            event = message.get("event")
            if not subscribed or channel_kind(channel) == "public" or not isinstance(event, str) or not event.startswith("client-"):
                return await error("Whispers need a private/presence subscription and a 'client-' event name.", channel)
            if len(json.dumps(message.get("data"))) > MAX_WHISPER_BYTES:
                return await error("Whisper too large.", channel)
            await self.send(channel, event, message.get("data"), exclude=socket_id)
        else:
            await error(f"Unknown action [{action}].", channel)

    async def _joined(self, channel: str, socket_id: str, ws: WebSocket, member: dict[str, Any]) -> None:
        await self._update_members(channel, lambda m: m.__setitem__(socket_id, member))
        members = await self._members(channel)
        await ws.send_json({"event": "presence:here", "channel": channel, "members": list(members.values())})
        await self.send(channel, "presence:joining", member, exclude=socket_id)

    async def _left(self, channel: str, socket_id: str) -> None:
        if channel_kind(channel) != "presence":
            return
        members = await self._members(channel)
        member = members.get(socket_id)
        await self._update_members(channel, lambda m: m.pop(socket_id, None))
        if member is not None:
            await self.send(channel, "presence:leaving", member)

    # -- testing -----------------------------------------------------------------------------------------------------------------------------------
    def fake(self) -> "BroadcastFake":
        fake = BroadcastFake(self.app)
        self.app.instance("broadcast", fake)
        return fake


class BroadcastFake(BroadcastManager):
    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.sent: list[dict[str, Any]] = []

    async def send(self, channel: str | list[str], event: str, data: Any, exclude: str | None = None) -> None:
        for name in ([channel] if isinstance(channel, str) else channel):
            self.sent.append({"channel": name, "event": event, "data": json.loads(dumps(data))})

    def assert_broadcast(self, event: Any, channel: str | None = None, callback: Callable[[dict[str, Any]], bool] | None = None) -> None:
        name = event if isinstance(event, str) else event.__name__
        found = [s for s in self.sent if s["event"] == name and (channel is None or s["channel"] == channel) and (callback is None or callback(s["data"]))]
        assert found, f"The expected [{name}] broadcast was not sent."

    def assert_not_broadcast(self, event: Any) -> None:
        name = event if isinstance(event, str) else event.__name__
        assert not [s for s in self.sent if s["event"] == name], f"[{name}] was unexpectedly broadcast."

    def assert_nothing_broadcast(self) -> None:
        assert not self.sent, f"{len(self.sent)} broadcasts were sent unexpectedly."
