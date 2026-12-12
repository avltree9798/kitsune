"""The testing toolkit's own assertions: each must pass when it should and fail loudly when it should."""
import httpx
import pytest

from kitsune.facades import Route
from kitsune.testing import TestResponse, WebSocketRejected, make_client


def reply(status=200, json=None, text=None, headers=None):
    if json is not None:
        return TestResponse(httpx.Response(status, json=json, headers=headers))
    return TestResponse(httpx.Response(status, text=text or "", headers=headers))


def fails(fn, *args, **kw):
    with pytest.raises(AssertionError):
        fn(*args, **kw)


def test_status_assertions_pass_and_fail():
    for status, name in ((200, "assert_ok"), (201, "assert_created"), (204, "assert_no_content"), (404, "assert_not_found"), (403, "assert_forbidden"),
                         (401, "assert_unauthorised"), (422, "assert_unprocessable")):
        assert getattr(reply(status), name)() is not None
        fails(getattr(reply(418), name))
    assert reply(205).assert_no_content(205) and reply(299).assert_successful()
    fails(reply(300).assert_successful)
    fails(reply(199).assert_successful)
    assert reply(302, headers={"location": "http://testserver/dash?x=1"}).assert_redirect("/dash").assert_redirect("http://testserver/dash?x=1").assert_redirect()
    fails(reply(302, headers={"location": "/other"}).assert_redirect, "/dash")
    fails(reply(200).assert_redirect)
    assert reply(307, headers={"location": "/x"}).assert_redirect("/x")


def test_body_and_header_assertions():
    r = reply(200, text="hello world", headers={"X-Thing": "1"})
    assert r.assert_see("hello").assert_dont_see("zzz").assert_header("x-thing").assert_header("X-Thing", "1")
    fails(r.assert_see, "zzz")
    fails(r.assert_dont_see, "hello")
    fails(r.assert_header, "x-missing")
    fails(r.assert_header, "x-thing", "2")
    assert r.text == "hello world" and r.status_code == 200 and r.headers["x-thing"] == "1"


def test_json_assertions():
    data = {"a": 1, "b": {"c": [1, 2, 3], "d": "x"}, "items": [{"id": 1, "n": "a"}, {"id": 2, "n": "b"}], "errors": {"email": ["bad"]}}
    r = reply(422, json=data)
    assert r.json("b.d") == "x" and r.json("nope", "dflt") == "dflt" and r.json()["a"] == 1
    r.assert_json({"a": 1}).assert_json({"b": {"c": [1, 2]}}).assert_json({"items": [{"id": 1}]}).assert_exact_json(data)
    for bad in ({"a": 2}, {"zzz": 1}, {"b": {"c": [1, 2, 3, 4]}}, {"b": {"c": [9]}}, {"a": {"x": 1}}, {"items": "no"}):
        fails(r.assert_json, bad)
    fails(r.assert_exact_json, {"a": 1})
    r.assert_json_path("b.c.1", 2)
    fails(r.assert_json_path, "b.c.1", 9)
    fails(r.assert_json_path, "b.zzz", 1)
    r.assert_json_count(3, "b.c").assert_json_count(2, "items")
    fails(r.assert_json_count, 9, "items")
    r.assert_json_structure(["a", {"b": ["d", {"c": []}], "items": [{"*": ["id", "n"]}]}])
    fails(r.assert_json_structure, ["zzz"])
    fails(r.assert_json_structure, [{"b": ["zzz"]}])
    fails(r.assert_json_structure, [{"items": [{"*": ["zzz"]}]}])
    r.assert_json_validation_errors("email").assert_json_missing_validation_errors("name")
    fails(r.assert_json_validation_errors, "name")
    fails(r.assert_json_missing_validation_errors, "email")
    fails(reply(200, json=data).assert_json_validation_errors, "email")
    reply(200, json={}).assert_json_missing_validation_errors("email")
    reply(200, json={"errors": None}).assert_json_missing_validation_errors("email")


async def test_client_configuration_and_cookies(app, client):
    Route.get("/echo", lambda request: {"auth": request.headers.get("authorization"), "h": request.headers.get("x-one"), "two": request.headers.get("x-two"),
                                        "cookie": request.cookies.get("probe")})
    client.with_header("X-One", "1").with_headers({"X-Two": "2"}).with_token("tok")
    (await client.get("/echo")).assert_json({"auth": "Bearer tok", "h": "1", "two": "2"})
    (await client.get("/echo", headers={"X-One": "override"})).assert_json({"h": "override"})
    for method in ("post", "put", "patch"):
        Route.match([method], "/verbs", lambda: {"ok": True}).without_middleware("csrf")
        (await getattr(client, method)("/verbs", {"a": 1})).assert_ok()
    Route.delete("/verbs", lambda: {"ok": True}).without_middleware("csrf")
    (await client.delete("/verbs")).assert_ok()
    for method in ("post_json", "put_json", "patch_json"):
        (await getattr(client, method)("/verbs")).assert_ok()
        (await getattr(client, method)("/verbs", {"k": "v"}, headers={"X-Extra": "1"})).assert_ok()
    (await client.delete_json("/verbs", headers={"X-Extra": "1"})).assert_ok()
    client.set_cookie("probe", "chip")
    (await client.get("/echo")).assert_json({"cookie": "chip"})
    assert client.cookie("probe") == "chip" and client.cookie("zzz") is None and client.plain_cookie("zzz") is None and client.plain_cookie("probe") == "chip"
    encrypted = app.make("crypt").encrypt_string("secret")
    client.set_cookie("sealed", encrypted)
    assert client.plain_cookie("sealed") == "secret"


async def test_session_assertions_across_drivers(app, client):
    Route.get("/remember", lambda request: request.session.put("k", {"n": 1}) or request.session.flash("status", "ok") or {"ok": 1}).middleware("web")
    (await client.get_json("/remember")).assert_ok()
    await client.assert_session_has("k")
    await client.assert_session_has("k.n", 1)
    with pytest.raises(AssertionError, match="missing"):
        await client.assert_session_has("zzz")
    with pytest.raises(AssertionError, match="expected"):
        await client.assert_session_has("k.n", 2)
    with pytest.raises(AssertionError, match="no validation errors"):
        await client.assert_session_has_errors("email")
    Route.post("/needs-email", lambda request: request.validate({"email": "required"})).middleware("web").without_middleware("csrf")
    (await client.post("/needs-email", {})).assert_redirect()
    await client.assert_session_has_errors("email")
    with pytest.raises(AssertionError, match="no error for"):
        await client.assert_session_has_errors("name")
    assert (await client.session())["k"] == {"n": 1}


async def test_websocket_helpers(app, client):
    Route.websocket("/echo-ws", lambda ws: _echo(ws))
    Route.websocket("/bytes-ws", lambda ws: _bytes(ws))
    async with client.websocket("/echo-ws", headers={"Host": "other.test"}) as ws:
        await ws.send_text("hello")
        assert await ws.receive_text() == "echo:hello"
        await ws.send_json({"a": 1})
        assert await ws.receive_json() == {"echo": {"a": 1}}
        await ws.expect_no_message(0.05)
        await ws.send_text("again")
        with pytest.raises(AssertionError, match="unexpected WebSocket message"):
            await ws.expect_no_message()
        await ws.close()
        await ws.close()                                                                        # closing twice is harmless
    client.set_cookie("probe", "c")
    async with client.websocket("/echo-ws?x=1") as ws:
        await ws.send_text("q")
        assert await ws.receive_text() == "echo:q"
    async with client.websocket("/bytes-ws") as ws:
        await ws.send_bytes(b"\x01\x02")
        assert await ws.receive_bytes() == b"\x01\x02"
    with pytest.raises(WebSocketRejected):
        async with client.websocket("/missing-ws"):
            pass
    async with client.websocket("/echo-ws", headers={"Cookie": "own=1"}) as ws:
        await ws.send_text("z")
        assert await ws.receive_text() == "echo:z"


async def _echo(ws):
    import json

    await ws.accept()
    async for text in ws.iter_text():
        if text.startswith("{"):
            await ws.send_json({"echo": json.loads(text)})
        elif text == "again":
            await ws.send_text("again-1")
        else:
            await ws.send_text(f"echo:{text}")


async def _bytes(ws):
    await ws.accept()
    await ws.send_bytes(await ws.receive_bytes())


async def test_make_client_without_migrating(app):
    async with make_client(app, migrate=False, follow_redirects=True) as c:
        assert c._client.follow_redirects is True
    assert app._started is False
