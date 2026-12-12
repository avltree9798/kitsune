"""Response classes and helpers exercised directly."""
import datetime as dt
import decimal
import enum
import json
import uuid
from collections import UserList

import pytest

from kitsune.http.context import reset_current_request, set_current_request
from kitsune.http.request import Request
from kitsune.http.response import HTMLResponse, JsonResponse, Redirect, Response, ResponseFactory, back, dumps, json_default, redirect, redirect_route


class Colour(enum.Enum):
    RED = "red"


class WithJson:
    def __json__(self):
        return {"j": 1}


class WithToList:
    def to_list(self):
        return [1, 2]


class WithToDict:
    def to_dict(self):
        return {"d": 1}


class WithDump:
    def model_dump(self):
        return {"m": 1}


class Iterable:
    def __iter__(self):
        return iter([])

    def all(self):
        return [7, 8]


def test_json_default_handles_every_supported_type():
    when = dt.datetime(2024, 1, 2, 3, 4, 5)
    assert json_default(when) == "2024-01-02T03:04:05" and json_default(when.date()) == "2024-01-02" and json_default(when.time()) == "03:04:05"
    assert json_default(decimal.Decimal("1.50")) == "1.50"
    u = uuid.uuid4()
    assert json_default(u) == str(u) and json_default(Colour.RED) == "red"
    assert sorted(json_default({2, 1})) == [1, 2] and json_default(frozenset({3})) == [3] and json_default(UserList([1])) == [1]
    assert json_default(b"caf\xc3\xa9\xff") == "café�"
    assert json_default(WithJson()) == {"j": 1} and json_default(WithToList()) == [1, 2] and json_default(WithToDict()) == {"d": 1} and json_default(WithDump()) == {"m": 1}
    assert json_default(Iterable()) == [7, 8]
    with pytest.raises(TypeError, match="not JSON serialisable"):
        json_default(object())
    assert dumps({"é": when}) == '{"é": "2024-01-02T03:04:05"}'


def test_fluent_response_helpers():
    from kitsune.http.cookies import Cookie

    response = Response("x").with_header("X-A", "1").with_headers({"X-B": "2", "X-C": "3"}).with_cookie(Cookie("c", "v"))
    assert response.headers["x-a"] == "1" and response.headers["x-b"] == "2" and response.headers["x-c"] == "3" and "c=v" in response.headers["set-cookie"]
    assert isinstance(HTMLResponse("<p>"), Response) is False and HTMLResponse("<p>").with_header("A", "b").headers["a"] == "b"
    assert json.loads(JsonResponse({"a": [1]}, pretty=True).body) == {"a": [1]} and b"\n" in JsonResponse({"a": 1}, pretty=True).body and b"\n" not in JsonResponse({"a": 1}).body


class FakeSession:
    def __init__(self, previous=None):
        self.flashed = {}
        self.previous = previous

    def flash(self, key, value=True):
        self.flashed[key] = value

    def get(self, key, default=None):
        return self.previous if key == "_previous.url" else default


def with_request(session=None, headers=None, query="", body=None):
    request = Request.create("/x", "POST", query, headers)
    if session is not None:
        request.set_session(session)
    if body is not None:
        request._input = body
    return request, set_current_request(request)


def test_redirect_flashes_only_when_a_session_exists():
    redirect("/a").with_("k", "v").with_errors({"f": ["bad"]}).with_input({"x": 1})                  # no current request: harmless
    request, token = with_request()
    try:
        redirect("/a").with_("k", "v").with_errors({"f": ["bad"]}).with_input()                         # a request without a session: harmless too
    finally:
        reset_current_request(token)
    session = FakeSession()
    request, token = with_request(session, body={"name": "A", "password": "secret", "_token": "t", "password_confirmation": "s", "upload": type("F", (), {"filename": "f"})()})
    try:
        r = redirect("/a b?x=1#frag", 301)
        assert r.status_code == 301 and r.headers["location"] == "/a%20b?x=1#frag"
        r.with_("k", "v").with_({"a": 1, "b": 2}).with_errors({"f": ["bad"]}, "login").with_input()
        from kitsune.validation.message_bag import MessageBag

        redirect("/a").with_errors(MessageBag({"g": ["worse"]}))
        redirect("/a").with_errors(type("E", (), {"errors": {"h": ["also"]}})())
        redirect("/a").with_input({"keep": 1})
    finally:
        reset_current_request(token)
    assert session.flashed["k"] == "v" and session.flashed["a"] == 1 and session.flashed["b"] == 2
    assert session.flashed["errors"] == {"default": {"h": ["also"]}}
    assert session.flashed["_old_input"] == {"keep": 1}


def test_with_input_excludes_secrets_and_uploads():
    session = FakeSession()
    request, token = with_request(session, body={"name": "A", "password": "x", "password_confirmation": "x", "_token": "t", "file": type("F", (), {"filename": "f"})()})
    try:
        redirect("/").with_input()
    finally:
        reset_current_request(token)
    assert session.flashed["_old_input"] == {"name": "A"}


def test_named_redirects_and_back(app):
    from kitsune.facades import Route

    Route.get("/named/{id}", lambda id: id).name("named.show")
    assert redirect_route("named.show", {"id": 3}).headers["location"].endswith("/named/3")
    assert redirect().headers["location"] == "/" and redirect(None, 303).status_code == 303
    assert back().headers["location"] == "/" and back(fallback="/home").headers["location"] == "/home"
    request, token = with_request(FakeSession("/before"), headers={"referer": "/from-referer"})
    try:
        assert back().headers["location"] == "/from-referer"
    finally:
        reset_current_request(token)
    request, token = with_request(FakeSession("/before"))
    try:
        assert back().headers["location"] == "/before" and back(301).status_code == 301
    finally:
        reset_current_request(token)
    request, token = with_request(FakeSession(None))
    try:
        assert back(fallback="/fb").headers["location"] == "/fb"
    finally:
        reset_current_request(token)
    request, token = with_request()
    try:
        assert back(fallback="/fb").headers["location"] == "/fb"
    finally:
        reset_current_request(token)


async def test_response_factory(tmp_path):
    f = ResponseFactory()
    assert isinstance(f({"a": 1}), JsonResponse) and isinstance(f([1]), JsonResponse) and f(b"raw").body == b"raw" and f(bytearray(b"ba")).body == b"ba"
    assert f("<p>").media_type == "text/html" and f(5, 201, {"X": "1"}).status_code == 201 and f.make("t").body == b"t"
    assert json.loads(f.json().body) == {} and json.loads(f.json({"a": 1}, 202).body) == {"a": 1}
    assert f.no_content().status_code == 204 and f.no_content(205).status_code == 205 and f.text("hi").media_type == "text/plain"
    path = tmp_path / "d.txt"
    path.write_text("data")
    download = f.download(str(path), "name.txt")
    assert download.filename == "name.txt" and "attachment" in download.headers["content-disposition"]
    assert f.stream(iter([b"a"]), media_type="text/plain").media_type == "text/plain"
    assert isinstance(f.redirect_to("/x", 301), Redirect) and f.redirect_to("/x").status_code == 302
