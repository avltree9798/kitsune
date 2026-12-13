"""Reverb, against real sockets: a real uvicorn server, real WebSocket clients speaking the Pusher protocol, signed HTTP API calls, and two servers sharing a real Redis."""
import asyncio
import json
import socket
import time
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
import websockets

from kitsune.reverb import PusherClient, RedisScaler, Reverb, ReverbApp, channel_auth, protocol, sign_request, user_auth, verify_request

APP = dict(app_id="app-1", key="key-1", secret="secret-1")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def serving(reverb: Reverb):
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(reverb, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    task = asyncio.ensure_future(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    try:
        yield port
    finally:
        server.should_exit = True
        await task


class Socket:
    """A Pusher client: frames in and out as dicts, with ``data`` decoded."""

    def __init__(self, connection) -> None:
        self.connection = connection
        self.socket_id: str | None = None

    @classmethod
    @asynccontextmanager
    async def open(cls, port, key="key-1", **kwargs):
        async with websockets.connect(f"ws://127.0.0.1:{port}/app/{key}?protocol=7&client=js&version=8.0", **kwargs) as connection:
            socket_ = cls(connection)
            yield socket_

    async def frame(self, timeout=3.0):
        raw = json.loads(await asyncio.wait_for(self.connection.recv(), timeout))
        if isinstance(raw.get("data"), str):
            try:
                raw["data"] = json.loads(raw["data"])
            except ValueError:
                pass
        return raw

    async def connect(self):
        frame = await self.frame()
        assert frame["event"] == "pusher:connection_established"
        self.socket_id = frame["data"]["socket_id"]
        return frame

    async def send(self, event, data=None, channel=None):
        message = {"event": event}
        if data is not None:
            message["data"] = data
        if channel is not None:
            message["channel"] = channel
        await self.connection.send(json.dumps(message))

    async def subscribe(self, channel, auth=None, channel_data=None):
        data = {"channel": channel}
        if auth is not None:
            data["auth"] = auth
        if channel_data is not None:
            data["channel_data"] = channel_data
        await self.send("pusher:subscribe", data)

    async def silence(self, timeout=0.2):
        try:
            raise AssertionError(f"unexpected frame {await self.frame(timeout)}")
        except asyncio.TimeoutError:
            pass


def private_auth(socket_id, channel, channel_data=None, secret="secret-1"):
    return channel_auth("key-1", secret, socket_id, channel, channel_data)


def member(user_id, **info):
    return json.dumps({"user_id": user_id, "user_info": info}, separators=(",", ":"))


def pusher(port, **kwargs) -> PusherClient:
    return PusherClient("app-1", "key-1", "secret-1", "127.0.0.1", port, **kwargs)


# ---- the handshake ---------------------------------------------------------------------------------------------------------------------------
async def test_connections_are_established_refused_and_limited():
    apps = [ReverbApp(**APP, activity_timeout=17), ReverbApp("off", "key-off", "s", enabled=False), ReverbApp("tight", "key-tight", "s", allowed_origins=["app.example.test", "*.cdn.test"]),
            ReverbApp("one", "key-one", "s", max_connections=1)]
    async with serving(Reverb(apps)) as port:
        async with Socket.open(port) as ws:
            frame = await ws.connect()
            assert frame["data"]["activity_timeout"] == 17 and "." in ws.socket_id and all(part.isdigit() for part in ws.socket_id.split("."))
        for key, code in (("nobody", 4001), ("key-off", 4003)):
            async with Socket.open(port, key=key) as ws:
                assert (await ws.frame())["data"]["code"] == code
                with pytest.raises(websockets.ConnectionClosed) as closed:
                    await ws.frame()
                assert closed.value.rcvd.code == code
        async with Socket.open(port, key="key-tight", origin="https://evil.test") as ws:
            assert (await ws.frame())["data"] == {"code": 4009, "message": "Origin not allowed"}
        for origin in ("https://app.example.test", "https://img.cdn.test"):
            async with Socket.open(port, key="key-tight", origin=origin) as ws:
                await ws.connect()
        async with Socket.open(port, key="key-tight") as ws:                                          # no Origin header: not a browser
            await ws.connect()
        async with Socket.open(port, key="key-one") as first:
            await first.connect()
            async with Socket.open(port, key="key-one") as second:
                assert (await second.frame())["data"]["code"] == 4004
        async with Socket.open(port, key="key-one") as again:                                         # the slot is free again
            await again.connect()


async def test_pings_garbage_and_oversized_frames():
    async with serving(Reverb([ReverbApp(**APP, max_message_size=200)])) as port:
        async with Socket.open(port) as ws:
            await ws.connect()
            await ws.send("pusher:ping")
            assert (await ws.frame())["event"] == "pusher:pong"
            await ws.connection.send("this is not json")
            assert (await ws.frame())["data"]["code"] == 4200
            await ws.connection.send(json.dumps({"event": 5}))
            assert (await ws.frame())["data"]["message"] == "Invalid message format"
            await ws.connection.send(json.dumps({"no": "event"}))
            assert (await ws.frame())["data"]["code"] == 4200
            await ws.connection.send(json.dumps({"event": "pusher:subscribe", "data": {"channel": "x" * 400}}))
            assert (await ws.frame())["data"]["message"] == "Maximum message size exceeded"
            await ws.send("something:else", {"ignored": True})
            await ws.send("pusher:pong")
            await ws.send("pusher:subscribe", "not an object")
            assert (await ws.frame())["data"]["message"] == "Invalid channel name"
            await ws.send("pusher:subscribe", {"channel": "bad channel!"})
            assert (await ws.frame())["data"]["message"] == "Invalid channel name"
            await ws.send("pusher:unsubscribe", {"channel": "never-joined"})
            await ws.send("pusher:unsubscribe", "nonsense")
            await ws.silence()


async def test_idle_connections_are_pinged_and_then_closed():
    reverb = Reverb([ReverbApp(**APP, activity_timeout=0)], prune_interval=0.05)
    async with serving(reverb) as port:
        async with Socket.open(port) as quiet, Socket.open(port) as chatty:
            await quiet.connect()
            await chatty.connect()
            assert (await quiet.frame())["event"] == "pusher:ping"                                    # silence for too long: a ping
            await chatty.frame()                                                                       # (the chatty one is pinged too, and answers)
            await chatty.send("pusher:pong")
            with pytest.raises(websockets.ConnectionClosed) as closed:
                for _ in range(100):
                    await quiet.frame()
            assert closed.value.rcvd.code == 4201                                                      # it never answered
        assert reverb.connections["app-1"] == {} or len(reverb.connections["app-1"]) <= 1


# ---- channels --------------------------------------------------------------------------------------------------------------------------------
async def test_public_channels_receive_published_events_except_for_the_excluded_socket():
    reverb = Reverb([ReverbApp(**APP)])
    async with serving(reverb) as port:
        api = pusher(port)
        async with Socket.open(port) as a, Socket.open(port) as b:
            await a.connect()
            await b.connect()
            for ws in (a, b):
                await ws.subscribe("news")
                assert await ws.frame() == {"event": "pusher_internal:subscription_succeeded", "channel": "news", "data": {}}
                await ws.subscribe("news")                                                              # twice changes nothing
            await api.trigger("news", "headline", {"title": "Hello"})
            for ws in (a, b):
                assert await ws.frame() == {"event": "headline", "channel": "news", "data": {"title": "Hello"}}
            await api.trigger(["news", "other"], "again", "a plain string", socket_id=a.socket_id)
            assert (await b.frame())["data"] == "a plain string"
            await a.silence()
            await a.send("pusher:unsubscribe", {"channel": "news"})
            await api.trigger("news", "after-leaving", {})
            assert (await b.frame())["event"] == "after-leaving"
            await a.silence()
            assert await api.channels() == {"news": {}}
            assert (await api.channel("news", "subscription_count"))["subscription_count"] == 1


async def test_private_channels_need_a_valid_signature():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        async with Socket.open(port) as ws:
            await ws.connect()
            await ws.subscribe("private-orders.1")
            assert (await ws.frame())["data"]["code"] == 4009
            await ws.subscribe("private-orders.1", auth=private_auth(ws.socket_id, "private-orders.1", secret="wrong"))
            assert (await ws.frame())["data"]["code"] == 4009
            await ws.subscribe("private-orders.2", auth=private_auth(ws.socket_id, "private-orders.1"))                  # a signature for another channel
            assert (await ws.frame())["data"]["code"] == 4009
            await ws.subscribe("private-orders.1", auth=private_auth(ws.socket_id, "private-orders.1"))
            assert (await ws.frame())["event"] == "pusher_internal:subscription_succeeded"
            await ws.subscribe("private-encrypted-x", auth=private_auth(ws.socket_id, "private-encrypted-x"))
            assert (await ws.frame())["channel"] == "private-encrypted-x"


async def test_presence_members_are_announced_once_per_user():
    reverb = Reverb([ReverbApp(**APP)])
    async with serving(reverb) as port:
        api = pusher(port)
        ada, bob = member("1", name="Ada"), member("2", name="Bob")
        async with Socket.open(port) as a, Socket.open(port) as b, Socket.open(port) as a2:
            for ws in (a, b, a2):
                await ws.connect()
            await a.subscribe("presence-room", private_auth(a.socket_id, "presence-room", ada), ada)
            assert (await a.frame())["data"] == {"presence": {"count": 1, "ids": ["1"], "hash": {"1": {"name": "Ada"}}}}
            await b.subscribe("presence-room", private_auth(b.socket_id, "presence-room", bob), bob)
            assert (await b.frame())["data"]["presence"] == {"count": 2, "ids": ["1", "2"], "hash": {"1": {"name": "Ada"}, "2": {"name": "Bob"}}}
            assert await a.frame() == {"event": "pusher_internal:member_added", "channel": "presence-room", "data": {"user_id": "2", "user_info": {"name": "Bob"}}}
            await a2.subscribe("presence-room", private_auth(a2.socket_id, "presence-room", ada), ada)                   # Ada on a second device
            assert (await a2.frame())["data"]["presence"]["count"] == 2
            await a.silence()                                                                           # nobody is told: she is already here
            assert (await api.channels("presence-", "user_count")) == {"presence-room": {"user_count": 2}}
            assert (await api.channel("presence-room", "user_count,subscription_count")) == {"occupied": True, "user_count": 2, "subscription_count": 3}
            assert sorted(u["id"] for u in await api.users("presence-room")) == ["1", "2"]
            await a2.send("pusher:unsubscribe", {"channel": "presence-room"})
            await a.silence()                                                                           # one of her connections remains
            await b.send("client-typing", {"typing": True}, "presence-room")
            whisper = await a.frame()
            assert whisper == {"event": "client-typing", "channel": "presence-room", "data": {"typing": True}, "user_id": "2"}
            await b.silence()
            await a.send("pusher:unsubscribe", {"channel": "presence-room"})
            await a.connection.close()
            assert (await b.frame()) == {"event": "pusher_internal:member_removed", "channel": "presence-room", "data": {"user_id": "1"}}
        await asyncio.sleep(0.1)
        assert await api.channels() == {}


async def test_presence_channel_data_must_be_valid():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        async with Socket.open(port) as ws:
            await ws.connect()
            for bad in ("not json", json.dumps({"user_info": {}}), json.dumps(["x"])):
                await ws.subscribe("presence-x", private_auth(ws.socket_id, "presence-x", bad), bad)
                assert (await ws.frame())["data"]["code"] == 4009
            await ws.subscribe("presence-x", private_auth(ws.socket_id, "presence-x"))                  # no channel_data at all
            assert (await ws.frame())["data"]["code"] == 4009
            await ws.subscribe("presence-x", private_auth(ws.socket_id, "presence-x", member("9")), member("9"))
            assert (await ws.frame())["data"]["presence"]["hash"] == {"9": {}}


async def test_client_events_follow_the_rules():
    reverb = Reverb([ReverbApp(**APP), ReverbApp("quiet", "key-quiet", "s", client_events=False)])
    async with serving(reverb) as port:
        async with Socket.open(port) as a, Socket.open(port) as b:
            await a.connect()
            await b.connect()
            await a.subscribe("public")
            await a.frame()
            await a.send("client-x", {}, "public")
            assert (await a.frame())["data"]["code"] == 4009                                              # not on public channels
            await a.send("client-x", {}, "private-never-joined")
            assert (await a.frame())["data"]["code"] == 4009
            await a.send("client-x", {}, 5)
            assert (await a.frame())["data"]["code"] == 4009
            for ws in (a, b):
                await ws.subscribe("private-chat", private_auth(ws.socket_id, "private-chat"))
                await ws.frame()
            await a.send("client-hello", {"a": 1}, "private-chat")
            assert await b.frame() == {"event": "client-hello", "channel": "private-chat", "data": {"a": 1}}
            await a.silence()
            await a.send("client-raw", "text", "private-chat")
            assert (await b.frame())["data"] == "text"
        async with Socket.open(port, key="key-quiet") as q:
            await q.connect()
            await q.subscribe("private-q", channel_auth("key-quiet", "s", q.socket_id, "private-q"))
            await q.frame()
            await q.send("client-x", {}, "private-q")
            assert (await q.frame())["data"]["code"] == 4301


async def test_cache_channels_replay_the_last_event():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        api = pusher(port)
        async with Socket.open(port) as a:
            await a.connect()
            await a.subscribe("cache-weather")
            assert (await a.frame())["event"] == "pusher_internal:subscription_succeeded"
            assert (await a.frame()) == {"event": "pusher:cache_miss", "channel": "cache-weather"}
            await api.trigger("cache-weather", "forecast", {"sky": "clear"})
            assert (await a.frame())["data"] == {"sky": "clear"}
        async with Socket.open(port) as late:
            await late.connect()
            await late.subscribe("cache-weather")
            assert (await late.frame())["event"] == "pusher_internal:subscription_succeeded"
            assert await late.frame() == {"event": "forecast", "channel": "cache-weather", "data": {"sky": "clear"}}


async def test_signed_in_users_can_be_terminated():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        api = pusher(port)
        async with Socket.open(port) as a, Socket.open(port) as other:
            await a.connect()
            await other.connect()
            user_data = json.dumps({"id": "42", "name": "Ada"})
            await a.send("pusher:signin", {"auth": "key-1:bad", "user_data": user_data})
            assert (await a.frame())["data"]["code"] == 4009
            await a.send("pusher:signin", {"auth": user_auth("key-1", "secret-1", a.socket_id, "{}"), "user_data": "{}"})
            assert (await a.frame())["data"]["code"] == 4009                                              # a user needs an id
            await a.send("pusher:signin", {"auth": user_auth("key-1", "secret-1", a.socket_id, "nonsense"), "user_data": "nonsense"})
            assert (await a.frame())["data"]["code"] == 4009
            await a.send("pusher:signin", {"auth": user_auth("key-1", "secret-1", a.socket_id, user_data), "user_data": user_data})
            assert await a.frame() == {"event": "pusher:signin_success", "data": {"user_data": user_data}}
            await api.terminate_user_connections("42")
            assert (await a.frame())["data"]["message"] == "Connection terminated"
            with pytest.raises(websockets.ConnectionClosed):
                await a.frame()
            await other.silence()


# ---- the HTTP API ----------------------------------------------------------------------------------------------------------------------------
async def call(port, method, path, params=None, payload=None, key="key-1", secret="secret-1", timestamp=None, tamper=None):
    body = json.dumps(payload).encode() if payload is not None else b""
    query = sign_request(key, secret, method, path, params, body, timestamp)
    if tamper:
        query = tamper(query)
    async with httpx.AsyncClient() as http:
        return await http.request(method, f"http://127.0.0.1:{port}{path}", params=query, content=body)


async def test_api_requests_must_be_signed_correctly():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        path = "/apps/app-1/events"
        event = {"name": "e", "channel": "c", "data": "{}"}
        assert (await call(port, "POST", path, payload=event)).status_code == 200
        assert (await call(port, "POST", "/apps/nope/events", payload=event)).status_code == 404
        cases = {
            "wrong secret": dict(secret="nope"),
            "wrong key": dict(key="nope"),
            "stale timestamp": dict(timestamp=int(time.time()) - 3600),
            "future timestamp": dict(timestamp=int(time.time()) + 3600),
            "tampered body": dict(tamper=lambda q: {**q, "body_md5": "0" * 32}),
            "no signature": dict(tamper=lambda q: {k: v for k, v in q.items() if k != "auth_signature"}),
            "bad timestamp": dict(tamper=lambda q: {**q, "auth_timestamp": "yesterday"}),
        }
        for name, kwargs in cases.items():
            response = await call(port, "POST", path, payload=event, **kwargs)
            assert response.status_code == 401, name
        assert (await call(port, "GET", "/apps/app-1/channels")).status_code == 200                      # GET: no body, no body_md5
        async with httpx.AsyncClient() as http:
            assert (await http.get(f"http://127.0.0.1:{port}/up")).json() == {"status": "ok"}
            assert (await http.post(f"http://127.0.0.1:{port}{path}", json=event)).status_code == 401      # unsigned


async def test_api_validation():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        events = "/apps/app-1/events"
        for payload, status in (({"channel": "c", "data": "x"}, 400), ({"name": "e", "channel": "c"}, 400), ({"name": "e", "data": "x"}, 400), ({"name": "e", "channels": [], "data": "x"}, 400),
                                ({"name": "e", "channels": ["bad name"], "data": "x"}, 400), ({"name": "e", "channels": "c", "data": "x"}, 400), (["not", "a", "dict"], 400),
                                ({"name": "e", "channels": [f"c{i}" for i in range(101)], "data": "x"}, 400), ({"name": "e", "channel": "c", "data": "x" * 11_000}, 413),
                                ({"name": "e", "channel": "c", "data": {"object": "is encoded for you"}}, 200)):
            assert (await call(port, "POST", events, payload=payload)).status_code == status, payload
        async with httpx.AsyncClient() as http:
            raw = b"{not json"
            query = sign_request("key-1", "secret-1", "POST", events, None, raw)
            assert (await http.post(f"http://127.0.0.1:{port}{events}", params=query, content=raw)).status_code == 400
        batch = "/apps/app-1/batch_events"
        good = {"channel": "c", "name": "e", "data": "{}"}
        assert (await call(port, "POST", batch, payload={"batch": [good] * 10})).status_code == 200
        for payload in ({"batch": [good] * 11}, {"batch": []}, {"nothing": 1}, {"batch": ["nope"]}, {"batch": [{"name": "e"}]}):
            assert (await call(port, "POST", batch, payload=payload)).status_code == 400, payload
        assert (await call(port, "GET", "/apps/app-1/channels", {"info": "user_count"})).status_code == 400            # only for presence- prefixes
        assert (await call(port, "GET", "/apps/app-1/channels/public/users")).status_code == 400
        assert (await call(port, "GET", "/apps/app-1/channels/nothing-here")).json() == {"occupied": False}
        assert (await call(port, "GET", "/apps/app-1/channels/presence-nothing", {"info": "user_count,subscription_count"})).json() == {"occupied": False, "user_count": 0, "subscription_count": 0}


async def test_the_batch_endpoint_delivers_each_event():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        async with Socket.open(port) as ws:
            await ws.connect()
            await ws.subscribe("a")
            await ws.frame()
            await pusher(port).trigger_batch([{"channel": "a", "name": "one", "data": {"n": 1}}, {"channel": "b", "name": "ignored", "data": "x"}, {"channel": "a", "name": "two", "data": "2"}])
            assert [(await ws.frame())["event"], (await ws.frame())["event"]] == ["one", "two"]


async def test_the_client_reports_api_errors():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        with pytest.raises(RuntimeError, match="401"):
            await PusherClient("app-1", "key-1", "wrong", "127.0.0.1", port).trigger("c", "e", {})
        assert await pusher(port).channel("quiet") == {"occupied": False}


def test_signatures():
    assert protocol.string_to_sign("post", "/p", {"B": "2", "a": "1", "auth_signature": "x"}) == "POST\n/p\na=1&b=2"
    query = sign_request("k", "s", "POST", "/p", {"x": 1}, b"{}", 1000)
    verify_request("k", "s", "POST", "/p", "&".join(f"{k}={v}" for k, v in query.items()), b"{}", now=1000)
    with pytest.raises(protocol.ApiAuthError):
        verify_request("k", "s", "POST", "/p", "&".join(f"{k}={v}" for k, v in query.items()), b"{}", now=5000)
    assert protocol.encode("e") == '{"event":"e"}' and protocol.encode("e", {"a": 1}, "c") == '{"event":"e","channel":"c","data":"{\\"a\\":1}"}'
    assert json.loads(protocol.error_frame(4999, None))["data"] == '{"code":4999,"message":"Error"}'
    assert not protocol.verify_channel_auth("k", "s", 5, "1.2", "private-x") and protocol.valid_channel_name("private-x.y") and not protocol.valid_channel_name(5)


async def test_origin_patterns():
    app = ReverbApp("a", "k", "s", allowed_origins=["example.test", "*.example.test"])
    assert app.origin_allowed("https://example.test") and app.origin_allowed("https://api.example.test") and not app.origin_allowed("https://example.org") and app.origin_allowed(None)
    assert not app.origin_allowed("https://evilexample.test") and ReverbApp("b", "k", "s").origin_allowed("https://anything.test")


# ---- scaling over redis ----------------------------------------------------------------------------------------------------------------------
async def test_two_servers_share_events_presence_and_terminations_over_redis():
    import redis.asyncio as aioredis

    channel = f"reverb-test-{time.time_ns()}"
    clients = [aioredis.Redis(host="127.0.0.1", port=56379, db=7, decode_responses=True) for _ in range(2)]
    one = Reverb([ReverbApp(**APP)], RedisScaler(clients[0], channel))
    two = Reverb([ReverbApp(**APP)], RedisScaler(clients[1], channel))
    try:
        async with serving(one) as port_one, serving(two) as port_two:
            ada, bob = member("1", name="Ada"), member("2", name="Bob")
            async with Socket.open(port_one) as a, Socket.open(port_two) as b, Socket.open(port_two) as c:
                for ws in (a, b, c):
                    await ws.connect()
                await a.subscribe("presence-room", private_auth(a.socket_id, "presence-room", ada), ada)
                await a.frame()
                await b.subscribe("presence-room", private_auth(b.socket_id, "presence-room", bob), bob)
                assert (await b.frame())["data"]["presence"]["ids"] == ["1", "2"]                          # b learns about a, who is on the other server
                assert (await a.frame())["event"] == "pusher_internal:member_added"
                await c.subscribe("shared")
                await c.frame()
                await a.subscribe("shared")
                await a.frame()
                await pusher(port_one).trigger("shared", "hello", {"from": "one"})
                for ws in (a, c):
                    assert (await ws.frame())["data"] == {"from": "one"}
                await pusher(port_two).trigger("shared", "hello", {"from": "two"}, socket_id=c.socket_id)
                assert (await a.frame())["data"] == {"from": "two"}
                await c.silence()
                assert await pusher(port_one).channels("presence-", "user_count") == {"presence-room": {"user_count": 2}}      # counted across both servers
                assert (await pusher(port_two).channel("shared", "subscription_count"))["subscription_count"] == 2
                assert sorted(u["id"] for u in await pusher(port_two).users("presence-room")) == ["1", "2"]
                await a.send("pusher:signin", {"auth": user_auth("key-1", "secret-1", a.socket_id, json.dumps({"id": "7"})), "user_data": json.dumps({"id": "7"})})
                assert (await a.frame())["event"] == "pusher:signin_success"
                await pusher(port_two).terminate_user_connections("7")                                     # sent to the other server, reaches the connection on this one
                assert (await a.frame())["data"]["message"] == "Connection terminated"
                assert (await b.frame())["event"] == "pusher_internal:member_removed"
            assert await pusher(port_one).channels() == {}
        assert await one.cluster_users(one.apps[0], "presence-room") == {}
    finally:
        for client in clients:
            await client.aclose()


async def test_a_missing_answer_does_not_block_the_cluster_forever():
    import redis.asyncio as aioredis

    client = aioredis.Redis(host="127.0.0.1", port=56379, db=7, decode_responses=True)
    ghost = aioredis.Redis(host="127.0.0.1", port=56379, db=7, decode_responses=True)
    channel = f"reverb-test-{time.time_ns()}"
    pubsub = ghost.pubsub()
    await pubsub.subscribe(channel)                                                                      # a server that listens but never answers
    reverb = Reverb([ReverbApp(**APP)], RedisScaler(client, channel), request_timeout=0.2)
    try:
        async with serving(reverb) as port:
            started = time.monotonic()
            assert (await pusher(port).channels()) == {}
            assert 0.15 <= time.monotonic() - started < 3
    finally:
        await pubsub.aclose()
        await ghost.aclose()
        await client.aclose()


# ---- the application side: auth endpoints, the broadcast driver and the commands -----------------------------------------------------------------------
@pytest.fixture
def configured(app):
    config = app.make("config")
    config.set("reverb.apps", [{**APP, "allowed_origins": ["*"]}])
    return app


async def test_the_channel_auth_endpoint_signs_what_the_application_allows(configured, client):
    from app.models.user import User
    from kitsune.facades import Broadcast

    Broadcast.channel("presence-bare.{room}", lambda user, room: True)                                      # (the fixture app registers the others in routes/channels.py)
    form = lambda socket_id, name: {"socket_id": socket_id, "channel_name": name}
    (await client.post_json("/broadcasting/auth", form("1.2", "private-orders.1"))).assert_forbidden()      # guests are refused
    user = await User.create({"name": "Ada", "email": "ada@example.com", "password": "x"})
    client.acting_as(user)
    allowed = (await client.post_json("/broadcasting/auth", form("1.2", f"private-orders.{user.id}"))).json()
    assert allowed == {"auth": channel_auth("key-1", "secret-1", "1.2", f"private-orders.{user.id}")}
    (await client.post_json("/broadcasting/auth", form("1.2", "private-orders.999"))).assert_forbidden()
    (await client.post_json("/broadcasting/auth", form("1.2", "private-unregistered"))).assert_forbidden()
    presence = (await client.post_json("/broadcasting/auth", form("1.2", "presence-room.blue"))).json()
    assert json.loads(presence["channel_data"]) == {"user_id": str(user.id), "user_info": {"id": user.id, "info": {"name": "Ada"}}}
    assert presence["auth"] == channel_auth("key-1", "secret-1", "1.2", "presence-room.blue", presence["channel_data"])
    bare = (await client.post_json("/broadcasting/auth", form("1.2", "presence-bare.x"))).json()
    assert json.loads(bare["channel_data"]) == {"user_id": str(user.id), "user_info": {}}
    for body in ({"socket_id": "1.2"}, {"channel_name": "private-x"}, form("1.2", "public-channel"), form("1.2", "bad name!")):
        (await client.post_json("/broadcasting/auth", body)).assert_status(422)
    configured.make("config").set("reverb.apps", [])
    (await client.post_json("/broadcasting/auth", form("1.2", f"private-orders.{user.id}"))).assert_status(500)


async def test_the_user_auth_endpoint_signs_the_signed_in_user(configured, client):
    from app.models.user import User

    (await client.post_json("/broadcasting/user-auth", {"socket_id": "1.2"})).assert_forbidden()
    user = await User.create({"name": "Ada", "email": "ada@example.com", "password": "x"})
    client.acting_as(user)
    (await client.post_json("/broadcasting/user-auth", {})).assert_status(422)
    body = (await client.post_json("/broadcasting/user-auth", {"socket_id": "1.2"})).json()
    assert json.loads(body["user_data"]) == {"id": str(user.id), "user_info": {"name": "Ada"}}
    assert body["auth"] == user_auth("key-1", "secret-1", "1.2", body["user_data"])


async def test_applications_publish_to_reverb_through_the_broadcast_driver(configured, client):
    from kitsune.facades import Broadcast, Event

    async with serving(configured.make("reverb")) as port:
        config = configured.make("config")
        for driver in ("reverb", "pusher"):
            config.set("broadcasting.default", driver)
            config.set(f"broadcasting.connections.{driver}", {**APP, "host": "127.0.0.1", "port": port, "scheme": "http"})
            async with Socket.open(port) as ws:
                await ws.connect()
                await ws.subscribe("news")
                await ws.frame()
                await Broadcast.send("news", "Headline", {"title": driver})
                assert await ws.frame() == {"event": "Headline", "channel": "news", "data": {"title": driver}}
                await Broadcast.send(["news", "other"], "Quiet", {}, exclude=ws.socket_id)
                await ws.silence()

                class Published:
                    should_broadcast = True

                    def broadcast_on(self):
                        return ["news"]

                    def broadcast_as(self):
                        return "Published"

                    def broadcast_with(self):
                        return {"id": 5}

                await Event.dispatch(Published())
                assert (await ws.frame())["event"] == "Published"
    config.set("broadcasting.default", "null")


async def test_the_reverb_server_is_built_from_config(configured):
    config = configured.make("config")
    reverb = configured.make("reverb")
    assert [(a.app_id, a.key, a.activity_timeout, a.max_message_size) for a in reverb.apps] == [("app-1", "key-1", 30, 10_000)] and reverb.scaler is None
    config.set("reverb.apps", [{**APP, "ping_interval": 5, "activity_timeout": 9, "max_message_size": 99, "max_connections": 3, "client_events": False, "enabled": False,
                                "allowed_origins": ["x.test"]}])
    config.set("reverb.servers.reverb.scaling", {"enabled": True, "channel": "custom", "connection": "default"})
    config.set("database.redis.connections.default", {"host": "127.0.0.1", "port": 56379, "db": 7})
    configured.forget_instance("reverb")
    built = configured.make("reverb")
    assert built.scaler.channel == "custom" and built.apps[0].max_connections == 3 and built.apps[0].client_events is False and not built.apps[0].enabled
    assert built.apps[0].allowed_origins == ["x.test"] and built.apps[0].ping_interval == 5
    await configured.make("redis").close()


async def test_the_start_and_restart_commands(tmp_path):
    from kitsune.console.command import Output
    from kitsune.foundation import Application
    from kitsune.reverb import ReverbServiceProvider

    port = free_port()
    app = Application.configure(tmp_path / "reverb").with_config({"session.driver": "array", "cache.default": "memory", "reverb.restart_check_interval": 0.05,
                                                                  "reverb.apps": [dict(APP)]}).create()
    app.register(ReverbServiceProvider)
    console = app.make("console")
    runner = asyncio.ensure_future(asyncio.to_thread(console.main, ["reverb:start", "--host=127.0.0.1", f"--port={port}"]))
    try:
        for _ in range(100):
            try:
                async with Socket.open(port) as ws:
                    await ws.connect()
                    break
            except OSError:
                await asyncio.sleep(0.05)
        else:
            raise AssertionError("the server never came up")
        out = Output(__import__("io").StringIO(), colour=False)
        assert await console.run(["reverb:restart"], out) == 0 and "restart signal" in out.stream.getvalue()
        assert await asyncio.wait_for(runner, 15) == 0                                                    # the running server saw the signal and stopped
    finally:
        if not runner.done():
            runner.cancel()
    empty = Application.configure(tmp_path / "empty").with_config({"session.driver": "array", "cache.default": "memory"}).create()
    empty.register(ReverbServiceProvider)
    assert await asyncio.to_thread(empty.make("console").main, ["reverb:start"]) == 1


# ---- edge cases ------------------------------------------------------------------------------------------------------------------------------
async def test_every_endpoint_rejects_a_bad_signature():
    async with serving(Reverb([ReverbApp(**APP)])) as port:
        for method, path, payload in (("POST", "/apps/app-1/batch_events", {"batch": []}), ("GET", "/apps/app-1/channels", None), ("GET", "/apps/app-1/channels/c", None),
                                      ("GET", "/apps/app-1/channels/presence-c/users", None), ("POST", "/apps/app-1/users/1/terminate_connections", {})):
            assert (await call(port, method, path, payload=payload, secret="wrong")).status_code == 401, path


async def test_dead_sockets_are_dropped_and_failures_never_escape():
    class Dead:
        application_state = websockets.protocol.State.CLOSED

        async def send_text(self, text):
            raise RuntimeError("gone")

        async def close(self, code):
            raise RuntimeError("gone")

    from kitsune.reverb.server import Connection

    reverb = Reverb([ReverbApp(**APP)])
    app = reverb.apps[0]
    dead = Connection(app, Dead(), "1.1")
    assert await dead.send("x") is False
    await dead.close(4200)                                                                              # neither raises
    raising = Connection(app, type("W", (), {"application_state": __import__("starlette.websockets", fromlist=["WebSocketState"]).WebSocketState.CONNECTED,
                                             "send_text": Dead.send_text, "close": Dead.close})(), "1.2")
    assert await raising.send("x") is False
    reverb.connections["app-1"]["1.2"] = raising
    reverb.channels["app-1"]["news"] = {"1.2": raising}
    raising.channels.add("news")
    await reverb._deliver("app-1", "news", protocol.encode("e", "{}", "news"), None)                    # a failing delivery drops that connection
    assert reverb.connections["app-1"] == {} and reverb.channels["app-1"] == {}
    assert reverb.local_info("app-1") == {}
    await reverb.prune()                                                                                 # nothing to prune
    fresh = Connection(app, Dead(), "1.3")
    reverb.connections["app-1"]["1.3"] = fresh
    await reverb.prune()                                                                                 # recently seen: left alone
    assert fresh.ponged
    await reverb.stop()
    await reverb.stop()                                                                                  # stopping twice is harmless


async def test_a_scaler_survives_garbage_and_can_be_stopped_twice():
    import redis.asyncio as aioredis

    channel = f"reverb-test-{time.time_ns()}"
    client = aioredis.Redis(host="127.0.0.1", port=56379, db=7, decode_responses=True)
    scaler = RedisScaler(client, channel)
    await scaler.stop()                                                                                  # never started
    seen = []

    async def handler(payload):
        seen.append(payload)
        if payload.get("explode"):
            raise RuntimeError("handler failed")

    await scaler.start(handler)
    try:
        await client.publish(channel, "not json")
        await scaler.publish({"explode": True})
        await scaler.publish({"fine": True})
        for _ in range(100):
            if len(seen) >= 2:
                break
            await asyncio.sleep(0.02)
        assert seen == [{"explode": True}, {"fine": True}] and await scaler.subscribers() == 1
    finally:
        await scaler.stop()
        await scaler.stop()
        await client.aclose()
