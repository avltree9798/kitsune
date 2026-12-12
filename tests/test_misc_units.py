"""Global helper functions, data helpers, log channels, websocket request conveniences, lazy exports and model route keys."""
import datetime as dt
import logging
import os

import pytest

import kitsune
from kitsune import helpers as h
from kitsune.http.context import reset_current_request, set_current_request
from kitsune.http.request import Request
from kitsune.http.websocket import WebSocket
from kitsune.log.manager import LogManager
from kitsune.session.store import ArrayHandler, Store
from kitsune.support.helpers import blank, data_forget, data_get, data_has, data_set, import_string, tap, value
from app.models.post import Post


async def test_global_helpers(app, client):
    from kitsune.facades import Route

    Route.get("/h/{id}", lambda id: id).name("h.show")
    assert h.app() is app and h.app("config") is app.make("config") and h.config("app.name") and h.config({"zz": 1}) is None and h.config("zz") == 1
    assert h.route("h.show", {"id": 1}).endswith("/h/1") and h.route("h.show", id=2).endswith("/h/2") and h.url("a").endswith("/a") and h.asset("x.css").endswith("/x.css")
    assert h.request() is None and h.session("k", "d") == "d" and h.old("k", "d") == "d" and h.csrf_token() == ""
    request = Request(Request.create("/x").scope | {"app": app})
    request.set_session(Store("s", ArrayHandler(1)))
    request.session.regenerate_token()
    request.session.put("k", "v")
    token = set_current_request(request)
    try:
        assert h.request() is request and h.session() is request.session and h.session("k") == "v" and h.csrf_token() == request.session.token()
    finally:
        reset_current_request(token)
    assert h.auth() is app.make("auth").guard() and h.auth("api") is app.make("auth").guard("api") and h.cache() is app.make("cache")
    assert isinstance(h.now(), dt.datetime) and h.today().hour == 0 and h.bcrypt("pw") != "pw"
    assert h.logger() is app.make("log") and h.logger("a message", {"k": 1}) is None
    assert h.trans("missing.key") == "missing.key" and h.trans_choice("missing.key", 2) == "missing.key"
    assert list(h.collect([1, 2])) == [1, 2] and list(h.collect()) == []
    assert h.base_path("a") == app.base_path("a") and h.storage_path("a") == app.storage_path("a") and h.database_path("a") == app.database_path("a") and h.resource_path("a") == app.resource_path("a")
    fired = []
    app.make("events").listen("h.event", lambda *a: fired.append(a))
    await h.event("h.event", 1)
    assert fired == [(1,)]


def test_data_helpers():
    data = {"a": {"b": [{"c": 1}, {"c": 2}]}, "m": {"x": {"c": 5}, "y": {"c": 6}}}
    assert data_get(data, "a.b.1.c") == 2 and data_get(data, "a.b.-1.c") == 2 and data_get(data, "a.b.9.c", "d") == "d" and data_get(data, None) is data
    assert data_get(data, "a.b.*.c") == [1, 2] and data_get(data, "m.*.c") == [5, 6] and data_get(data, "a.b.*") == data["a"]["b"] and data_get(data, "a.b.c.*", "d") == "d" and data_get(data, "m.x.c.*", lambda: "lazy") == "lazy"
    assert data_get(data, ["a", "b"]) == data["a"]["b"] and data_get(data, "zzz", lambda: "called") == "called"

    class Obj:
        attr = {"deep": 1}

    assert data_get({"o": Obj()}, "o.attr.deep") == 1 and data_get(Obj(), "attr") == {"deep": 1} and data_get(5, "x", "d") == "d"
    assert data_has(data, "a.b") and not data_has(data, "a.z") and data_has({"n": None}, "n")
    target = {"k": 1}
    data_set(target, "a.b.c", 1)
    data_set(target, "a.b.d", 2)
    data_set(target, "k", 9, overwrite=False)
    data_set(target, "n", 3, overwrite=False)
    data_set(target, "k2.x", 1)
    target["lst"] = [1]
    data_set(target, "lst.x", 5)
    assert target["a"] == {"b": {"c": 1, "d": 2}} and target["k"] == 1 and target["n"] == 3 and target["lst"] == [1]
    data_forget(target, "a.b.c")
    data_forget(target, "missing.deeper")
    data_forget(target, "k.x")
    data_forget(target, "lst.0")
    assert target["a"]["b"] == {"d": 2}
    assert blank(None) and blank("  ") and blank([]) and blank({}) and not blank(0) and not blank(False) and not blank("x") and not blank(object()) and not blank(0.0)
    assert value(lambda x: x * 2, 4) == 8 and value(5) == 5 and tap([1], lambda o: o.append(2)) == [1, 2] and tap("x") == "x"
    assert import_string("os.path.join") is os.path.join and import_string("os.path:join") is os.path.join and import_string("os") is os


def test_lazy_package_exports():
    assert kitsune.Application is not None and kitsune.__version__
    with pytest.raises(AttributeError, match="no attribute 'Nope'"):
        kitsune.Nope


def test_model_route_keys():
    class Slugged(Post):
        route_key_name = "title"

    assert Post.get_route_key_name() == "id" and Slugged.get_route_key_name() == "title"
    assert Slugged(title="t").get_route_key() == "t" and Post(title="t", id=5).get_route_key() == 5
    assert Post.table_name() == "posts"


def test_log_channels_drivers_and_context(app, tmp_path):
    from kitsune.support.context import Context

    cfg = {"default": "stack", "channels": {
        "stack": {"driver": "stack", "channels": ["one", "two"]},
        "one": {"driver": "single", "path": str(tmp_path / "logs" / "one.log"), "level": "info"},
        "two": {"driver": "daily", "path": str(tmp_path / "logs" / "two.log"), "days": 3},
        "err": {"driver": "stderr", "level": "bogus"}, "quiet": {"driver": "null"}, "odd": {"driver": "carrier-pigeon"},
    }}
    app.make("config").set("logging", cfg)
    manager = LogManager(app)
    manager.debug("hidden at info level")
    manager.info("visible", {"k": 1})
    Context.add("request_id", "abc")
    try:
        manager.warning("with context")
    finally:
        Context.flush()
    for level in ("notice", "error", "critical", "alert", "emergency"):
        getattr(manager, level)(f"{level} message", exc_info=None)
    manager.channel("quiet").info("nothing")
    manager.channel("err").error("to stderr")
    assert manager.channel("one") is manager.channel("one")
    with pytest.raises(KeyError, match="Log channel \\[nope\\]"):
        manager.channel("nope")
    with pytest.raises(ValueError, match="Unsupported log driver"):
        manager.channel("odd")
    with pytest.raises(AttributeError):
        manager.not_a_level
    manager.close()
    one = (tmp_path / "logs" / "one.log").read_text()
    assert "visible" in one and '"k": 1' in one and "hidden at info level" not in one and "request_id" in one and "emergency message" in one
    assert "to stderr" not in one
    manager.close()


def test_websocket_exposes_request_properties(app):
    request = Request(Request.create("/ws", query="x=1", headers={"cookie": "a=b", "x-h": "1"}).scope | {"app": app})
    ws = WebSocket(request, request.scope, None, None)
    assert ws.headers["x-h"] == "1" and ws.query_params["x"] == "1" and ws.cookies["a"] == "b" and ws.url.path == "/ws" and ws.client.host == "127.0.0.1" and ws.state == "connecting"
