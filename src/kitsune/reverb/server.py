"""Reverb: a WebSocket server that speaks the Pusher Channels protocol, so Laravel Echo, pusher-js and every Pusher server library work against it unchanged.

One process serves any number of applications (key, secret and limits each). To scale horizontally, run several processes behind a load balancer and give them the same
Redis: events, terminations and "who is on this channel?" questions travel over Redis pub/sub, and the state itself lives only in the live processes.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import urlparse

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from kitsune.reverb import protocol
from kitsune.reverb.protocol import ApiAuthError, encode, error_frame


@dataclass
class ReverbApp:
    app_id: str
    key: str
    secret: str
    allowed_origins: list[str] = field(default_factory=lambda: ["*"])
    ping_interval: int = 60                    # seconds between looking for idle connections
    activity_timeout: int = 30                 # advertised to clients: how long silence is tolerated before they ping
    max_message_size: int = 10_000             # bytes a client may send in one frame
    max_connections: int | None = None
    client_events: bool = True                 # may subscribers whisper `client-*` events to each other?
    enabled: bool = True

    def origin_allowed(self, origin: str | None) -> bool:
        if not origin or "*" in self.allowed_origins:
            return True                                         # not a browser: nothing ambient to protect
        host = urlparse(origin).netloc.lower() or origin.lower()
        return any(host == pattern.lower() or (pattern.startswith("*.") and host.endswith(pattern[1:].lower())) for pattern in self.allowed_origins)


class Connection:
    def __init__(self, app: ReverbApp, ws: WebSocket, socket_id: str) -> None:
        self.app, self.ws, self.id = app, ws, socket_id
        self.channels: set[str] = set()
        self.members: dict[str, dict[str, Any]] = {}            # channel -> {"user_id", "user_info"} for presence subscriptions
        self.user: dict[str, Any] | None = None                 # set by pusher:signin
        self.last_seen = time.monotonic()
        self.ponged = True

    async def send(self, text: str) -> bool:
        try:
            if self.ws.application_state == WebSocketState.CONNECTED:
                await self.ws.send_text(text)
                return True
        except Exception:
            pass
        return False

    async def close(self, code: int, message: str | None = None) -> None:
        await self.send(error_frame(code, message))
        try:
            await self.ws.close(code)
        except Exception:
            pass


class RedisScaler:
    """Fan-out between Reverb processes over Redis pub/sub."""

    def __init__(self, client: Any, channel: str = "reverb") -> None:
        self.client, self.channel = client, channel
        self._task: asyncio.Task[None] | None = None
        self._pubsub: Any = None

    async def start(self, handler: Any) -> None:
        self._pubsub = self.client.pubsub()
        await self._pubsub.subscribe(self.channel)

        async def listen() -> None:
            while True:
                message = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message and message.get("type") == "message":
                    try:
                        await handler(json.loads(message["data"]))
                    except Exception:
                        continue

        self._task = asyncio.ensure_future(listen())

    async def publish(self, payload: dict[str, Any]) -> None:
        await self.client.publish(self.channel, json.dumps(payload))

    async def subscribers(self) -> int:
        return int(dict(await self.client.pubsub_numsub(self.channel)).get(self.channel, 0))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._pubsub is not None:
            await self._pubsub.aclose()
            self._pubsub = None


class Reverb:
    def __init__(self, apps: list[ReverbApp], scaler: RedisScaler | None = None, request_timeout: float = 1.0, prune_interval: float | None = None) -> None:
        self.apps = apps
        self.by_key = {a.key: a for a in apps}
        self.by_id = {a.app_id: a for a in apps}
        self.scaler = scaler
        self.request_timeout = request_timeout
        self.prune_interval = prune_interval
        self.connections: dict[str, dict[str, Connection]] = {a.app_id: {} for a in apps}
        self.channels: dict[str, dict[str, dict[str, Connection]]] = {a.app_id: {} for a in apps}          # app -> channel -> socket id -> connection
        self.cached: dict[tuple[str, str], str] = {}
        self._pending: dict[str, tuple[int, list[Any], asyncio.Event]] = {}
        self._prune_task: asyncio.Task[None] | None = None
        self.asgi = Starlette(routes=[
            WebSocketRoute("/app/{key}", self.socket),
            Route("/apps/{app_id}/events", self.api_events, methods=["POST"]),
            Route("/apps/{app_id}/batch_events", self.api_batch, methods=["POST"]),
            Route("/apps/{app_id}/channels", self.api_channels, methods=["GET"]),
            Route("/apps/{app_id}/channels/{channel}", self.api_channel, methods=["GET"]),
            Route("/apps/{app_id}/channels/{channel}/users", self.api_users, methods=["GET"]),
            Route("/apps/{app_id}/users/{user_id}/terminate_connections", self.api_terminate, methods=["POST"]),
            Route("/up", self.up, methods=["GET"]),
        ], lifespan=self._lifespan)

    # -- lifecycle --------------------------------------------------------------------------------------------------------------------
    @asynccontextmanager
    async def _lifespan(self, _: Any) -> AsyncIterator[None]:
        await self.start()
        try:
            yield
        finally:
            await self.stop()

    async def start(self) -> None:
        if self.scaler is not None:
            await self.scaler.start(self._receive)
        self._prune_task = asyncio.ensure_future(self._prune_loop())

    async def stop(self) -> None:
        if self._prune_task is not None:
            self._prune_task.cancel()
            await asyncio.gather(self._prune_task, return_exceptions=True)
            self._prune_task = None
        for connections in list(self.connections.values()):
            for connection in list(connections.values()):
                await connection.close(4200)
        if self.scaler is not None:
            await self.scaler.stop()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        await self.asgi(scope, receive, send)

    async def _prune_loop(self) -> None:
        interval = self.prune_interval or min((a.ping_interval for a in self.apps), default=60)
        while True:
            await asyncio.sleep(interval)
            await self.prune()

    async def prune(self) -> None:
        """Ping connections that have been quiet for longer than the activity timeout; close the ones that never answered the previous ping."""
        now = time.monotonic()
        for connections in list(self.connections.values()):
            for connection in list(connections.values()):
                if now - connection.last_seen <= connection.app.activity_timeout:
                    continue
                if not connection.ponged:
                    await connection.close(4201)
                    await self.disconnect(connection)
                else:
                    connection.ponged = False
                    await connection.send(encode("pusher:ping"))

    # -- WebSocket ------------------------------------------------------------------------------------------------------------------------------
    async def socket(self, ws: WebSocket) -> None:
        await ws.accept()
        app = self.by_key.get(ws.path_params["key"])
        socket_id = f"{secrets.randbelow(10 ** 9)}.{secrets.randbelow(10 ** 9)}"
        refusal = self._refusal(app, ws.headers.get("origin"))
        if refusal is not None:
            await ws.send_text(error_frame(refusal, "Origin not allowed" if refusal == 4009 else None))
            await ws.close(refusal)
            return
        assert app is not None
        connection = Connection(app, ws, socket_id)
        self.connections[app.app_id][socket_id] = connection
        await connection.send(encode("pusher:connection_established", {"socket_id": socket_id, "activity_timeout": app.activity_timeout}))
        try:
            while True:
                text = await ws.receive_text()
                await self.handle(connection, text)
        except WebSocketDisconnect:
            pass
        finally:
            await self.disconnect(connection)

    def _refusal(self, app: ReverbApp | None, origin: str | None) -> int | None:
        """The error code for a connection that may not be established, or ``None``."""
        if app is None:
            return 4001
        if not app.enabled:
            return 4003
        if not app.origin_allowed(origin):
            return 4009
        if app.max_connections is not None and len(self.connections[app.app_id]) >= app.max_connections:
            return 4004
        return None

    async def handle(self, connection: Connection, text: str) -> None:
        connection.last_seen, connection.ponged = time.monotonic(), True
        if len(text.encode("utf-8")) > connection.app.max_message_size:
            return await connection.send(error_frame(4200, "Maximum message size exceeded"))
        try:
            message = json.loads(text)
            event = message["event"]
            data = message.get("data")
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except ValueError:
                    pass
            if not isinstance(event, str):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            return await connection.send(error_frame(4200, "Invalid message format"))
        if event == "pusher:ping":
            await connection.send(encode("pusher:pong"))
        elif event == "pusher:subscribe":
            await self.subscribe(connection, data if isinstance(data, dict) else {})
        elif event == "pusher:unsubscribe":
            await self.unsubscribe(connection, (data or {}).get("channel") if isinstance(data, dict) else None)
        elif event == "pusher:signin":
            await self.signin(connection, data if isinstance(data, dict) else {})
        elif event.startswith("client-"):
            await self.client_event(connection, event, message.get("channel"), message.get("data"))

    async def signin(self, connection: Connection, data: dict[str, Any]) -> None:
        user_data = data.get("user_data")
        expected = protocol.user_auth(connection.app.key, connection.app.secret, connection.id, user_data if isinstance(user_data, str) else "")
        try:
            user = json.loads(user_data)
        except (TypeError, ValueError):
            user = None
        if not isinstance(user_data, str) or data.get("auth") != expected or not isinstance(user, dict) or "id" not in user:
            return await connection.send(error_frame(4009))
        connection.user = user
        await connection.send(encode("pusher:signin_success", {"user_data": user_data}))

    async def subscribe(self, connection: Connection, data: dict[str, Any]) -> None:
        app, channel = connection.app, data.get("channel")
        if not protocol.valid_channel_name(channel):
            return await connection.send(error_frame(4200, "Invalid channel name"))
        member: dict[str, Any] | None = None
        if protocol.is_private(channel):
            channel_data = data.get("channel_data") if protocol.is_presence(channel) else None
            if not protocol.verify_channel_auth(app.key, app.secret, data.get("auth"), connection.id, channel, channel_data if isinstance(channel_data, str) else None):
                return await connection.send(error_frame(4009))
            if protocol.is_presence(channel):
                try:
                    parsed = json.loads(channel_data)
                    member = {"user_id": str(parsed["user_id"]), "user_info": parsed.get("user_info") or {}}
                except (TypeError, ValueError, KeyError):
                    return await connection.send(error_frame(4009, "Invalid presence channel data"))
        if channel in connection.channels:
            return                                                                      # subscribing twice changes nothing
        others: dict[str, Any] = {}
        if member is not None:
            others = await self.cluster_users(app, channel)
        self.channels[app.app_id].setdefault(channel, {})[connection.id] = connection
        connection.channels.add(channel)
        if member is None:
            await connection.send(encode("pusher_internal:subscription_succeeded", {}, channel))
        else:
            connection.members[channel] = member
            await connection.send(encode("pusher_internal:subscription_succeeded", self._presence_payload({**others, member["user_id"]: member["user_info"]}), channel))
            if member["user_id"] not in others:
                await self.publish(app, channel, "pusher_internal:member_added", json.dumps(member, separators=(",", ":")), connection.id)
        if protocol.is_cache(channel):
            cached = self.cached.get((app.app_id, channel))
            await connection.send(cached if cached is not None else encode("pusher:cache_miss", None, channel))

    @staticmethod
    def _presence_payload(users: dict[str, Any]) -> dict[str, Any]:
        return {"presence": {"count": len(users), "ids": list(users), "hash": users}}

    async def unsubscribe(self, connection: Connection, channel: Any) -> None:
        if isinstance(channel, str) and channel in connection.channels:
            await self._leave(connection, channel)

    async def _leave(self, connection: Connection, channel: str) -> None:
        app = connection.app
        connection.channels.discard(channel)
        subscribers = self.channels[app.app_id].get(channel, {})
        subscribers.pop(connection.id, None)
        if not subscribers:
            self.channels[app.app_id].pop(channel, None)
        member = connection.members.pop(channel, None)
        if member is not None and member["user_id"] not in await self.cluster_users(app, channel):         # only when their last connection has gone
            await self.publish(app, channel, "pusher_internal:member_removed", json.dumps({"user_id": member["user_id"]}, separators=(",", ":")))

    async def disconnect(self, connection: Connection) -> None:
        if self.connections[connection.app.app_id].pop(connection.id, None) is None:
            return
        for channel in list(connection.channels):
            await self._leave(connection, channel)

    async def client_event(self, connection: Connection, event: str, channel: Any, data: Any) -> None:
        if not isinstance(channel, str) or channel not in connection.channels or not protocol.is_private(channel):
            return await connection.send(error_frame(4009, "The client is not subscribed to the channel, or it is not a private or presence channel"))
        if not connection.app.client_events:
            return await connection.send(error_frame(4301, "Client events are disabled"))
        frame: dict[str, Any] = {"event": event, "channel": channel, "data": data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))}
        if channel in connection.members:
            frame["user_id"] = connection.members[channel]["user_id"]
        await self._emit({"kind": "message", "app": connection.app.app_id, "channel": channel, "frame": json.dumps(frame, separators=(",", ":")), "except": connection.id})

    # -- publishing and cluster messaging --------------------------------------------------------------------------------------------------------------
    async def publish(self, app: ReverbApp, channel: str, event: str, data: str, except_socket: str | None = None) -> None:
        await self._emit({"kind": "message", "app": app.app_id, "channel": channel, "frame": encode(event, data, channel), "except": except_socket})

    async def _emit(self, payload: dict[str, Any]) -> None:
        if self.scaler is not None:
            await self.scaler.publish(payload)
        else:
            await self._receive(payload)

    async def _receive(self, payload: dict[str, Any]) -> None:
        kind, app_id = payload.get("kind"), payload.get("app")
        if kind == "message":
            await self._deliver(app_id, payload["channel"], payload["frame"], payload.get("except"))
        elif kind == "terminate":
            for connection in list(self.connections.get(app_id, {}).values()):
                if connection.user is not None and str(connection.user.get("id")) == str(payload["user_id"]):
                    await connection.close(4009, "Connection terminated")
                    await self.disconnect(connection)
        elif kind == "request":
            await self._emit({"kind": "response", "key": payload["key"], "data": self.local_info(app_id, payload.get("prefix"), payload.get("channel"))})
        elif kind == "response" and payload["key"] in self._pending:
            expected, responses, done = self._pending[payload["key"]]
            responses.append(payload["data"])
            if len(responses) >= expected:
                done.set()

    async def _deliver(self, app_id: str, channel: str, frame: str, except_socket: str | None) -> None:
        if protocol.is_cache(channel) and not json.loads(frame)["event"].startswith("pusher_internal:"):
            self.cached[(app_id, channel)] = frame
        for connection in list(self.channels.get(app_id, {}).get(channel, {}).values()):
            if connection.id != except_socket and not await connection.send(frame):
                await self.disconnect(connection)

    def local_info(self, app_id: str, prefix: str | None = None, channel: str | None = None) -> dict[str, Any]:
        """What this process knows about its channels: ``{name: {"subscriptions": n, "users": {user_id: user_info}}}``."""
        out: dict[str, Any] = {}
        for name, subscribers in self.channels.get(app_id, {}).items():
            if (channel is not None and name != channel) or (prefix and not name.startswith(prefix)):
                continue
            users = {c.members[name]["user_id"]: c.members[name]["user_info"] for c in subscribers.values() if name in c.members}
            out[name] = {"subscriptions": len(subscribers), "users": users}
        return out

    async def cluster_info(self, app: ReverbApp, prefix: str | None = None, channel: str | None = None) -> dict[str, Any]:
        """The same question asked of every process (just this one when there is no Redis)."""
        if self.scaler is None:
            return self.local_info(app.app_id, prefix, channel)
        key, done = uuid.uuid4().hex, asyncio.Event()
        responses: list[Any] = []
        self._pending[key] = (await self.scaler.subscribers(), responses, done)
        try:
            await self.scaler.publish({"kind": "request", "app": app.app_id, "key": key, "prefix": prefix, "channel": channel})
            try:
                await asyncio.wait_for(done.wait(), self.request_timeout)
            except asyncio.TimeoutError:
                pass
        finally:
            self._pending.pop(key, None)
        merged: dict[str, Any] = {}
        for response in responses:
            for name, info in response.items():
                entry = merged.setdefault(name, {"subscriptions": 0, "users": {}})
                entry["subscriptions"] += info["subscriptions"]
                entry["users"].update(info["users"])
        return merged

    async def cluster_users(self, app: ReverbApp, channel: str) -> dict[str, Any]:
        return (await self.cluster_info(app, None, channel)).get(channel, {"users": {}})["users"]

    # -- the HTTP API ---------------------------------------------------------------------------------------------------------------------------------
    async def _authenticated(self, request: Request) -> tuple[ReverbApp, bytes] | Response:
        app = self.by_id.get(request.path_params["app_id"])
        if app is None:
            return JSONResponse({"error": "Unknown application"}, status_code=404)
        body = await request.body()
        try:
            protocol.verify_request(app.key, app.secret, request.method, request.url.path, request.url.query, body)
        except ApiAuthError as exc:
            return PlainTextResponse(str(exc), status_code=401)
        return app, body

    @staticmethod
    def _json(body: bytes) -> Any:
        try:
            return json.loads(body or b"{}")
        except ValueError:
            return None

    async def _trigger(self, app: ReverbApp, payload: Any) -> Response | None:
        if not isinstance(payload, dict) or not isinstance(payload.get("name"), str) or "data" not in payload:
            return JSONResponse({"error": "The event needs a name and data"}, status_code=400)
        channels = payload.get("channels") if payload.get("channels") is not None else [payload.get("channel")]
        if not isinstance(channels, list) or not channels or not all(protocol.valid_channel_name(c) for c in channels):
            return JSONResponse({"error": "The event needs valid channels"}, status_code=400)
        if len(channels) > protocol.MAX_CHANNELS_PER_EVENT:
            return JSONResponse({"error": f"An event may target at most {protocol.MAX_CHANNELS_PER_EVENT} channels"}, status_code=400)
        data = payload["data"] if isinstance(payload["data"], str) else json.dumps(payload["data"], separators=(",", ":"))
        if len(data.encode("utf-8")) > protocol.MAX_EVENT_BYTES:
            return JSONResponse({"error": "The event data is too large"}, status_code=413)
        for channel in dict.fromkeys(channels):
            await self.publish(app, channel, payload["name"], data, payload.get("socket_id"))
        return None

    async def api_events(self, request: Request) -> Response:
        checked = await self._authenticated(request)
        if isinstance(checked, Response):
            return checked
        app, body = checked
        failure = await self._trigger(app, self._json(body))
        return failure or JSONResponse({})

    async def api_batch(self, request: Request) -> Response:
        checked = await self._authenticated(request)
        if isinstance(checked, Response):
            return checked
        app, body = checked
        payload = self._json(body)
        batch = payload.get("batch") if isinstance(payload, dict) else None
        if not isinstance(batch, list) or not 0 < len(batch) <= protocol.MAX_BATCH:
            return JSONResponse({"error": f"A batch holds 1 to {protocol.MAX_BATCH} events"}, status_code=400)
        for item in batch:
            failure = await self._trigger(app, {**item, "channels": [item.get("channel")]} if isinstance(item, dict) else None)
            if failure is not None:
                return failure
        return JSONResponse({})

    async def api_channels(self, request: Request) -> Response:
        checked = await self._authenticated(request)
        if isinstance(checked, Response):
            return checked
        app, _ = checked
        info = {i.strip() for i in request.query_params.get("info", "").split(",") if i.strip()}
        prefix = request.query_params.get("filter_by_prefix")
        if "user_count" in info and not (prefix or "").startswith("presence-"):
            return JSONResponse({"error": "user_count is only available for presence channels (filter_by_prefix=presence-)"}, status_code=400)
        out = {}
        for name, data in (await self.cluster_info(app, prefix)).items():
            out[name] = {"user_count": len(data["users"])} if "user_count" in info else {}
        return JSONResponse({"channels": out})

    async def api_channel(self, request: Request) -> Response:
        checked = await self._authenticated(request)
        if isinstance(checked, Response):
            return checked
        app, _ = checked
        name = request.path_params["channel"]
        info = {i.strip() for i in request.query_params.get("info", "").split(",") if i.strip()}
        data = (await self.cluster_info(app, None, name)).get(name)
        out: dict[str, Any] = {"occupied": data is not None}
        if "user_count" in info and protocol.is_presence(name):
            out["user_count"] = len(data["users"]) if data else 0
        if "subscription_count" in info:
            out["subscription_count"] = data["subscriptions"] if data else 0
        return JSONResponse(out)

    async def api_users(self, request: Request) -> Response:
        checked = await self._authenticated(request)
        if isinstance(checked, Response):
            return checked
        app, _ = checked
        name = request.path_params["channel"]
        if not protocol.is_presence(name):
            return JSONResponse({"error": "Users are only available on presence channels"}, status_code=400)
        return JSONResponse({"users": [{"id": user_id} for user_id in await self.cluster_users(app, name)]})

    async def api_terminate(self, request: Request) -> Response:
        checked = await self._authenticated(request)
        if isinstance(checked, Response):
            return checked
        app, _ = checked
        await self._emit({"kind": "terminate", "app": app.app_id, "user_id": request.path_params["user_id"]})
        return JSONResponse({})

    async def up(self, request: Request) -> Response:
        return JSONResponse({"status": "ok"})
