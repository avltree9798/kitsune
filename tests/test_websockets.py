"""WebSocket routes (handshake through the middleware pipeline) and broadcasting: public/private/presence channels, drivers, fakes."""
import asyncio
import json
import secrets

import pytest

from kitsune.broadcasting import BroadcastManager, PresenceChannel, PrivateChannel
from kitsune.broadcasting.channels import ChannelRegistry, channel_kind, event_channels, event_name, event_payload, valid_channel_name
from kitsune.facades import Broadcast, Event, Route
from kitsune.http import Request
from kitsune.http.websocket import WebSocket, WebSocketDisconnect
from kitsune.testing import WebSocketRejected
from app.models.user import User

LOG: list = []


@pytest.fixture(autouse=True)
def reset():
    LOG.clear()


@pytest.fixture
async def ann(app, client):
    return await User.create({"name": "Ann", "email": "ann@example.com", "password": "x"})


@pytest.fixture
async def bo(app, client):
    return await User.create({"name": "Bo", "email": "bo@example.com", "password": "x"})


# ---- websocket routes ---------------------------------------------------------------------------------------------------------------------
async def test_echo_with_params_text_bytes_and_json(app, client):
    @Route.websocket("/echo/{name}")
    async def echo(ws: WebSocket, name):
        await ws.accept()
        await ws.send_json({"hello": name, "q": ws.query_params.get("q"), "params": ws.params})
        text = await ws.receive_text()
        await ws.send_text(text.upper())
        await ws.send_bytes((await ws.receive_bytes())[::-1])
        data = await ws.receive_json()
        await ws.send_json({"sum": sum(data["n"])})

    async with client.websocket("/echo/zed?q=1") as ws:
        assert await ws.receive_json() == {"hello": "zed", "q": "1", "params": {"name": "zed"}}
        await ws.send_text("abc")
        assert await ws.receive_text() == "ABC"
        await ws.send_bytes(b"123")
        assert await ws.receive_bytes() == b"321"
        await ws.send_json({"n": [1, 2, 3]})
        assert await ws.receive_json() == {"sum": 6}


async def test_iter_helpers_and_clean_disconnects(app, client):
    @Route.websocket("/stream")
    async def stream(websocket):
        await websocket.accept()
        async for item in websocket.iter_json():
            await websocket.send_json({"seen": item})
        LOG.append("client left")

    @Route.websocket("/lines")
    async def lines(ws):
        await ws.accept()
        async for text in ws.iter_text():
            await ws.send_text(f"> {text}")
        LOG.append("lines done")

    async with client.websocket("/stream") as ws:
        await ws.send_json(1)
        await ws.send_json(2)
        assert [await ws.receive_json(), await ws.receive_json()] == [{"seen": 1}, {"seen": 2}]
    async with client.websocket("/lines") as ws:
        await ws.send_text("x")
        assert await ws.receive_text() == "> x"
    assert LOG == ["client left", "lines done"]


async def test_the_server_can_close_and_misuse_is_reported(app, client):
    @Route.websocket("/bye")
    async def bye(ws: WebSocket):
        with pytest.raises(RuntimeError, match="not connected"):
            await ws.receive_text()
        with pytest.raises(RuntimeError, match="not connected"):
            await ws.send_text("too early")
        await ws.accept()
        await ws.accept()                                              # accepting twice is harmless
        await ws.close(4001, "done")
        await ws.close()                                               # closing twice is harmless
        with pytest.raises(RuntimeError, match="not connected"):
            await ws.send_text("after close")

    async with client.websocket("/bye") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            await ws.receive_text()
        assert exc.value.code == 4001 and ws.closed_by_server == 4001


async def test_a_crashing_handler_closes_with_1011_and_unknown_paths_are_refused(app, client):
    @Route.websocket("/crash")
    async def crash(ws: WebSocket):
        await ws.accept()
        raise RuntimeError("handler bug")

    async with client.websocket("/crash") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            await ws.receive_text()
        assert exc.value.code == 1011
    with pytest.raises(WebSocketRejected):
        async with client.websocket("/no/such/socket"):
            pass
    (await client.get_json("/crash")).assert_not_found()                  # a plain GET to a websocket path is simply a 404


async def test_the_handshake_runs_the_middleware_pipeline_including_auth(app, client, ann):
    Route.websocket("/private", lambda ws: _accept_and_greet(ws)).middleware("web", "auth")
    with pytest.raises(WebSocketRejected) as exc:
        async with client.websocket("/private"):
            pass
    assert exc.value.code == 1008
    client.acting_as(ann)
    async with client.websocket("/private") as ws:
        assert await ws.receive_json() == {"user": "Ann"}


async def _accept_and_greet(ws):
    await ws.accept()
    user = await ws.user()
    await ws.send_json({"user": user.name})


async def test_websocket_routes_support_groups_names_and_decorators(app, client):
    with Route.prefix("v1").middleware("web"):
        @Route.websocket("/ping")
        async def ping(ws: WebSocket):
            await ws.accept()
            await ws.send_text("pong")

    async with client.websocket("/v1/ping") as ws:
        assert await ws.receive_text() == "pong"


# ---- broadcasting: channels ------------------------------------------------------------------------------------------------------------------------
def test_channel_helpers():
    assert str(PrivateChannel("a")) == "private-a" and str(PresenceChannel("b")) == "presence-b"
    assert channel_kind("x") == "public" and channel_kind("private-x") == "private" and channel_kind("presence-x") == "presence"
    assert valid_channel_name("orders.5") and valid_channel_name("private-a_b:c-d")
    assert not any(valid_channel_name(n) for n in ("", "a b", "a/b", "x" * 201, "../x", None, 5, "a\nb"))


async def test_channel_registry_authorisation_rules():
    reg = ChannelRegistry()
    reg.register("private-orders.{id}", lambda user, id: user["id"] == id)

    async def async_cb(user, room, seat):
        return {"seat": seat}

    reg.register("presence-room.{room}.{seat}", async_cb)
    assert await reg.authorise("public-news", None) is True                      # public channels need nothing
    assert await reg.authorise("private-orders.5", None) is False                # guests never get private channels
    assert await reg.authorise("private-orders.5", {"id": "5"}) is True and await reg.authorise("private-orders.6", {"id": "5"}) is False
    assert await reg.authorise("presence-room.a.3", {"id": 1}) == {"seat": "3"}
    assert await reg.authorise("private-unknown", {"id": 1}) is False             # unregistered private channel: denied
    assert await reg.authorise("private-orders.5.extra", {"id": "5"}) is False    # the pattern must match exactly


class OrderShipped:
    should_broadcast = True

    def __init__(self, order_id, total):
        self.order_id, self.total = order_id, total
        self._secret = "hidden"

    def broadcast_on(self):
        return [PrivateChannel(f"orders.{self.order_id}"), "public-feed"]


class Custom:
    should_broadcast = True

    def broadcast_on(self):
        return PresenceChannel("lobby")

    def broadcast_as(self):
        return "lobby.updated"

    def broadcast_with(self):
        return {"only": "this"}


def test_event_contract_helpers():
    e = OrderShipped(5, 9.5)
    assert event_channels(e) == ["private-orders.5", "public-feed"] and event_name(e) == "OrderShipped" and event_payload(e) == {"order_id": 5, "total": 9.5}
    c = Custom()
    assert event_channels(c) == ["presence-lobby"] and event_name(c) == "lobby.updated" and event_payload(c) == {"only": "this"}
    assert event_channels(object()) == []


# ---- broadcasting over the socket endpoint -----------------------------------------------------------------------------------------------------------
async def subscribe(ws, channel):
    await ws.send_json({"action": "subscribe", "channel": channel})
    return await ws.receive_json()


async def test_public_subscription_and_server_side_send(app, client):
    async with client.websocket("/broadcasting/socket") as a, client.websocket("/broadcasting/socket") as b:
        assert (await a.receive_json())["event"] == "connected" and (await b.receive_json())["event"] == "connected"
        assert await subscribe(a, "news") == {"event": "subscribed", "channel": "news"}
        assert await subscribe(a, "news") == {"event": "subscribed", "channel": "news"}             # idempotent
        await Broadcast.send("news", "Headline", {"title": "Hello", "when": __import__("datetime").date(2024, 1, 2)})
        assert await a.receive_json() == {"channel": "news", "event": "Headline", "data": {"title": "Hello", "when": "2024-01-02"}}
        await b.expect_no_message()                                                                    # b never subscribed
        await a.send_json({"action": "unsubscribe", "channel": "news"})
        assert (await a.receive_json())["event"] == "unsubscribed"
        await Broadcast.send("news", "Again", {})
        await a.expect_no_message()
        await a.send_json({"action": "ping"})
        assert await a.receive_json() == {"event": "pong"}


async def test_private_channels_require_login_and_a_matching_callback(app, client, ann, bo):
    async with client.websocket("/broadcasting/socket") as ws:
        await ws.receive_json()
        denied = await subscribe(ws, "private-orders.1")
        assert denied["event"] == "error" and denied["message"] == "Forbidden"                          # guest
    client.acting_as(ann)
    async with client.websocket("/broadcasting/socket") as ws:
        await ws.receive_json()
        assert (await subscribe(ws, f"private-orders.{ann.id}"))["event"] == "subscribed"
        assert (await subscribe(ws, f"private-orders.{bo.id}"))["message"] == "Forbidden"                # someone else's channel
        assert (await subscribe(ws, "private-unregistered"))["message"] == "Forbidden"
        await Broadcast.send(f"private-orders.{ann.id}", "Paid", {"amount": 5})
        assert (await ws.receive_json())["data"] == {"amount": 5}


async def test_presence_channels_report_members_joining_and_leaving(app, client, ann, bo):
    client.acting_as(ann)
    async with client.websocket("/broadcasting/socket") as a:
        await a.receive_json()
        assert (await subscribe(a, "presence-room.lobby"))["event"] == "subscribed"
        here = await a.receive_json()
        assert here["event"] == "presence:here" and here["members"] == [{"id": ann.id, "info": {"name": "Ann"}}]
        client.acting_as(bo)
        async with client.websocket("/broadcasting/socket") as b:
            await b.receive_json()
            await subscribe(b, "presence-room.lobby")
            assert [m["id"] for m in (await b.receive_json())["members"]] == [ann.id, bo.id]
            joining = await a.receive_json()
            assert joining["event"] == "presence:joining" and joining["data"] == {"id": bo.id, "info": {"name": "Bo"}}
        leaving = await a.receive_json()                                                                 # b's socket closed
        assert leaving["event"] == "presence:leaving" and leaving["data"]["id"] == bo.id
        await a.send_json({"action": "unsubscribe", "channel": "presence-room.lobby"})
        assert (await a.receive_json())["event"] == "unsubscribed"                                       # no longer a member: no leaving event for itself
        await a.expect_no_message()
        assert await app.make("broadcast")._members("presence-room.lobby") == {}                         # and the shared membership list is empty


async def test_whispers_are_limited_to_private_and_presence_client_events(app, client, ann, bo):
    client.acting_as(ann)
    async with client.websocket("/broadcasting/socket") as a:
        await a.receive_json()
        await subscribe(a, "presence-room.x")
        await a.receive_json()
        client.acting_as(bo)
        async with client.websocket("/broadcasting/socket") as b:
            await b.receive_json()
            await subscribe(b, "presence-room.x")
            await b.receive_json()
            await a.receive_json()                                                                       # joining
            await a.send_json({"action": "whisper", "channel": "presence-room.x", "event": "client-typing", "data": {"on": True}})
            assert (await b.receive_json())["event"] == "client-typing"
            await a.expect_no_message()                                                                  # the sender is excluded
            for bad in ({"event": "typing"}, {"event": 5}, {"event": "client-x", "channel": "presence-other"}, {"event": "client-x", "data": "z" * 20000}):
                await a.send_json({"action": "whisper", "channel": "presence-room.x", **bad})
                assert (await a.receive_json())["event"] == "error"
        await a.receive_json()                                                                           # leaving
        await subscribe(a, "open")
        await a.send_json({"action": "whisper", "channel": "open", "event": "client-x"})
        assert (await a.receive_json())["event"] == "error"                                              # no whispers on public channels


async def test_malformed_messages_and_limits_are_answered_not_fatal(app, client):
    async with client.websocket("/broadcasting/socket") as ws:
        await ws.receive_json()
        for bad in ([1, 2], {"nope": 1}, {"action": 5}, {"action": "subscribe"}, {"action": "subscribe", "channel": "../x"}, {"action": "teleport", "channel": "ok"}):
            await ws.send_json(bad)
            assert (await ws.receive_json())["event"] == "error"
        for i in range(100):
            await ws.send_json({"action": "subscribe", "channel": f"c{i}"})
            await ws.receive_json()
        await ws.send_json({"action": "subscribe", "channel": "one-too-many"})
        assert (await ws.receive_json())["message"] == "Too many subscriptions."
        await ws.send_text("{not json")
        assert (await ws.receive_json())["event"] == "error"
        with pytest.raises(WebSocketDisconnect) as exc:
            await ws.receive_json()
        assert exc.value.code == 1003


async def test_cross_site_websocket_hijacking_is_refused(app, client, ann):
    client.acting_as(ann)
    headers = {"Origin": "https://evil.example.net"}
    with pytest.raises(WebSocketRejected):
        async with client.websocket("/broadcasting/socket", headers=headers):
            pass                                                                                         # a cookie-bearing browser from another site
    async with client.websocket("/broadcasting/socket", headers={"Origin": "http://testserver"}) as ws:
        assert (await ws.receive_json())["event"] == "connected"                                        # same origin
    app.make("config").set("broadcasting.allowed_origins", ["https://app.example.com"])
    async with client.websocket("/broadcasting/socket", headers={"Origin": "https://app.example.com"}) as ws:
        assert (await ws.receive_json())["event"] == "connected"
    app.make("config").set("broadcasting.allowed_origins", ["*"])
    async with client.websocket("/broadcasting/socket", headers=headers) as ws:
        assert (await ws.receive_json())["event"] == "connected"


async def test_broadcast_events_flow_through_the_dispatcher(app, client, ann):
    client.acting_as(ann)
    async with client.websocket("/broadcasting/socket") as ws:
        await ws.receive_json()
        await subscribe(ws, f"private-orders.{ann.id}")
        await subscribe(ws, "public-feed")
        await app.make("events").dispatch(OrderShipped(ann.id, 12.5))
        got = sorted([await ws.receive_json(), await ws.receive_json()], key=lambda m: m["channel"])
        assert [(m["channel"], m["event"], m["data"]) for m in got] == [
            ("private-orders.%s" % ann.id, "OrderShipped", {"order_id": ann.id, "total": 12.5}),
            ("public-feed", "OrderShipped", {"order_id": ann.id, "total": 12.5})]


async def test_failing_sockets_are_dropped_from_the_hub(app, client):
    hub = app.make("broadcast").hub

    class Dead:
        async def send_json(self, message):
            raise ConnectionError("gone")

    hub.add("dead", Dead())
    hub.subscribe("dead", "room")
    assert await hub.deliver("room", {"x": 1}) == 0 and "dead" not in hub.sockets and "room" not in hub.subscriptions
    hub.unsubscribe("never", "never")


async def test_other_drivers_and_the_null_endpoint(app, client, tmp_path):
    cfg, bm = app.make("config"), app.make("broadcast")
    cfg.set("logging", {"default": "single", "channels": {"single": {"driver": "single", "path": str(tmp_path / "b.log")}}})
    app.forget_instance("log")
    cfg.set("broadcasting.default", "log")
    await bm.send("c", "E", {"a": 1})
    app.make("log").close()
    assert "Broadcast [c] E" in (tmp_path / "b.log").read_text()
    cfg.set("broadcasting.default", "null")
    await bm.send("c", "E", {})                                                                          # silently dropped
    from kitsune.foundation import Application

    quiet = Application.configure(tmp_path / "quiet").with_config({"broadcasting.default": "null", "session.driver": "array"}).create()
    assert not any(r.name_ == "broadcasting.socket" for r in quiet.make("router").routes)                # no endpoint unless switched on


async def test_the_broadcast_fake_records_and_asserts(app, client):
    fake = Broadcast.fake()
    await fake.send(["a", "b"], "Evt", {"n": 1})
    await app.make("events").dispatch(OrderShipped(1, 2))
    fake.assert_broadcast("Evt", "a")
    fake.assert_broadcast(OrderShipped, "private-orders.1", lambda d: d["total"] == 2)
    fake.assert_not_broadcast("Other")
    for failing in (lambda: fake.assert_broadcast("Missing"), lambda: fake.assert_broadcast("Evt", "zzz"), lambda: fake.assert_not_broadcast("Evt"),
                    lambda: fake.assert_nothing_broadcast()):
        with pytest.raises(AssertionError):
            failing()
    assert Broadcast.fake() is app.make("broadcast")


# ---- redis fan-out between "processes" ------------------------------------------------------------------------------------------------------------------
async def test_redis_driver_fans_out_to_every_process(app, client):
    cfg = app.make("config")
    cfg.set("broadcasting.default", "redis")
    cfg.set("broadcasting.connections.redis", {"host": "127.0.0.1", "port": 56379, "db": 0})

    class Sock:
        def __init__(self):
            self.got = []

        async def send_json(self, message):
            self.got.append(message)

    one, two = BroadcastManager(app), BroadcastManager(app)
    s1, s2 = Sock(), Sock()
    one.hub.add("s1", s1)
    one.hub.subscribe("s1", "global")
    two.hub.add("s2", s2)
    two.hub.subscribe("s2", "global")
    await one.start()
    await two.start()
    try:
        await one.send("global", "Ping", {"n": 1})
        for _ in range(50):
            if s1.got and s2.got:
                break
            await asyncio.sleep(0.05)
        expected = {"channel": "global", "event": "Ping", "data": {"n": 1}}
        assert s1.got == [expected] and s2.got == [expected]                  # published from process one, delivered by both
        await one.send("other", "Nobody", {})
        await asyncio.sleep(0.2)
        assert len(s1.got) == 1
    finally:
        await one.stop()
        await two.stop()
    await one.stop()                                                           # stopping twice is harmless


# ---- a real server and a real websocket client ---------------------------------------------------------------------------------------------------------
async def test_real_uvicorn_server_with_a_real_websocket_client(app, client):
    import socket

    import uvicorn
    import websockets

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    task = asyncio.ensure_future(server.serve())
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        async with websockets.connect(f"ws://127.0.0.1:{port}/broadcasting/socket") as sock:
            assert json.loads(await sock.recv())["event"] == "connected"
            await sock.send(json.dumps({"action": "subscribe", "channel": "live"}))
            assert json.loads(await sock.recv()) == {"event": "subscribed", "channel": "live"}
            await Broadcast.send("live", "Tick", {"n": 7})
            assert json.loads(await asyncio.wait_for(sock.recv(), 3)) == {"channel": "live", "event": "Tick", "data": {"n": 7}}
        with pytest.raises(Exception):
            async with websockets.connect(f"ws://127.0.0.1:{port}/broadcasting/socket", origin="https://evil.example.net"):
                pass                                                                  # the handshake is refused for a foreign Origin
    finally:
        server.should_exit = True
        await task
