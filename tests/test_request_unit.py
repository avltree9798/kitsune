"""Request helpers exercised directly (no server)."""
import pytest

from starlette.exceptions import HTTPException as StarletteHTTPException
from kitsune.http.request import Request, _assign_bracketed, _noop_receive, _noop_send


def build(method="GET", path="/", query="", headers=None, body=b"", client=("203.0.113.9", 5000), scheme="http", app=None):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": query.encode(), "headers": raw,
             "server": ("testserver", 80), "client": client, "scheme": scheme, "root_path": "", "app": app}
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


async def test_noop_transport_callables():
    assert (await _noop_receive())["type"] == "http.request"
    assert await _noop_send({}) is None
    assert (await Request.capture({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": []}, _noop_receive)).method == "GET"


def test_bracketed_keys_nest_and_degrade_safely():
    out = {}
    _assign_bracketed(out, "a[b][c]", 1)
    _assign_bracketed(out, "a[b][d]", 2)
    _assign_bracketed(out, "list[]", "x")
    _assign_bracketed(out, "list[]", "y")
    _assign_bracketed(out, "rows[][name]", "n1")
    _assign_bracketed(out, "matrix[][]", "m")
    _assign_bracketed(out, "plain", "p")
    _assign_bracketed(out, "[x]", "no-base")
    _assign_bracketed(out, "bad[", "unterminated")
    _assign_bracketed(out, "deep" + "[k]" * 30, "too-deep")
    assert out["a"] == {"b": {"c": 1, "d": 2}} and out["list"] == ["x", "y"] and out["plain"] == "p"
    assert out["rows"] == [{"name": "n1"}] and out["matrix"] == [["m"]]
    assert out["[x]"] == "no-base" and out["bad["] == "unterminated" and ("deep" + "[k]" * 30) in out
    clash = {"a": "scalar"}
    _assign_bracketed(clash, "a[b]", 1)                                                    # a scalar is never overwritten by a nested key
    assert clash["a"] == "scalar"
    mixed = {}
    _assign_bracketed(mixed, "a[b]", 1)
    _assign_bracketed(mixed, "a[]", 2)                                                    # appending to an existing dict is ignored
    assert mixed == {"a": {"b": 1}}
    pre = {"a": [1]}
    _assign_bracketed(pre, "a[b][]", 1)                                                   # a dict key inside a list is dropped, not crashed on
    assert isinstance(pre["a"], list)


async def test_bodies_are_parsed_by_content_type():
    r = build("POST", headers={"content-type": "application/json"}, body=b'{"a": {"b": 1}, "_method": "PUT"}')
    await r.parse()
    assert r.json_payload == {"a": {"b": 1}, "_method": "PUT"} and r.input("a.b") == 1 and r.method == "PUT"
    r = build("POST", headers={"content-type": "application/json"}, body=b"[1, 2]")
    await r.parse()
    assert r.json_payload == [1, 2] and r.all() == {}
    r = build("POST", headers={"content-type": "application/json"}, body=b"{broken")
    await r.parse()
    assert r.json_payload is None
    r = build("POST", headers={"content-type": "application/json"}, body=b"  ")
    await r.parse()
    assert r.json_payload is None
    r = build("POST", headers={"content-type": "application/json"}, body=b"[" * 100000)
    await r.parse()
    assert r.json_payload is None
    r = build("POST", headers={"content-type": "application/x-www-form-urlencoded"}, body=b"a[]=1&a[]=2&b[c]=3&_method=DELETE")
    await r.parse()
    assert r.post("a") == ["1", "2"] and r.post("b.c") == "3" and r.method == "DELETE"
    r = build("POST", headers={"content-type": "application/x-www-form-urlencoded", "x-http-method-override": "PATCH"}, body=b"a=1")
    await r.parse()
    assert r.method == "PATCH"
    r = build("POST", headers={"content-type": "application/x-www-form-urlencoded"}, body=b"_method=GET")
    await r.parse()
    assert r.method == "POST"                                                              # only PUT/PATCH/DELETE may be spoofed
    r = build("GET", headers={"x-http-method-override": "DELETE"})
    await r.parse()
    assert r.method == "GET"                                                               # and only from POST
    boundary = "XBOUNDARYX"
    multipart = (f'--{boundary}\r\nContent-Disposition: form-data; name="title"\r\n\r\nhello\r\n'
                 f'--{boundary}\r\nContent-Disposition: form-data; name="doc"; filename="a.txt"\r\nContent-Type: text/plain\r\n\r\nfile body\r\n'
                 f'--{boundary}\r\nContent-Disposition: form-data; name="empty"; filename=""\r\nContent-Type: application/octet-stream\r\n\r\n\r\n'
                 f'--{boundary}--\r\n').encode()
    r = build("POST", headers={"content-type": f"multipart/form-data; boundary={boundary}"}, body=multipart)
    await r.parse()
    assert r.input("title") == "hello" and r.has_file("doc") and not r.has_file("empty") and list(r.all_files()) == ["doc"] and r.file("nope", "d") == "d"
    r = build("POST", headers={"content-type": "multipart/form-data; boundary=zzz"}, body=b"this is not multipart")
    with pytest.raises(StarletteHTTPException) as caught:
        await r.parse()
    assert caught.value.status_code == 400


async def test_input_accessors():
    r = build("POST", query="q=1&both=query", headers={"content-type": "application/x-www-form-urlencoded"}, body=b"both=body&name=Ann&empty=&flag=yes&n=12&bad=zz&neg=-3")
    await r.parse()
    assert r.all()["both"] == "body" and r.input("q") == "1" and r.query("q") == "1" and r.query() == {"q": "1", "both": "query"} and r.post("q") is None
    assert r.all(["name", "missing"]) == {"name": "Ann", "missing": None}
    assert r.only("name", ["flag", "missing"]) == {"name": "Ann", "flag": "yes"} and "name" not in r.except_("name", ["flag"]) and "flag" not in r.except_(["flag"])
    assert r.has("name", "flag") and not r.has("name", "zzz") and r.has_any("zzz", "name") and not r.has_any("zzz")
    assert r.filled("name") and not r.filled("empty") and not r.filled("name", "empty") and r.missing("zzz") and not r.missing("name", "zzz")
    assert r.boolean("flag") is True and r.boolean("name") is False and r.boolean("zzz") is False and r.boolean("zzz", True) is True
    assert r.integer("n") == 12 and r.integer("bad", 5) == 5 and r.integer("neg") == -3 and r.integer("zzz") == 0
    assert r.merge({"added": 1}).input("added") == 1 and r.replace({"only": 1}).post() == {"only": 1}


def test_request_information():
    r = build(headers={"authorization": "Bearer tok123", "user-agent": "UA", "host": "example.test", "cookie": "a=1; b=2", "accept": "application/json, text/plain"})
    assert r.header("user-agent") == "UA" and r.header("zzz", "d") == "d" and r.bearer_token() == "tok123" and r.cookie("a") == "1" and r.cookie("zzz", "d") == "d"
    assert build(headers={"authorization": "Bearer   "}).bearer_token() is None and build(headers={"authorization": "Basic abc"}).bearer_token() is None and build().bearer_token() is None
    assert r.path() == "/" and build(path="/a/b/").path() == "a/b" and r.user_agent() == "UA" and r.host() == "example.test" and not r.secure() and build(scheme="https").secure()
    assert build(path="/x", query="a=1").url_without_query().endswith("/x") and "a=1" in build(path="/x", query="a=1").full_url()
    assert r.is_method("get") and not r.is_method("post")
    assert build(path="/admin/users").is_("admin/*") and build(path="/").is_("/") and not build(path="/x").is_("admin/*", ["y"])
    assert r.wants_json() and build(headers={"accept": "application/vnd.api+json"}).wants_json() and not build(headers={"accept": "text/html"}).wants_json() and not build().wants_json()
    assert build(headers={"content-type": "application/json"}).is_json() and not build().is_json()
    assert build(headers={"x-requested-with": "XMLHttpRequest"}).ajax() and not build().ajax()
    assert build(headers={"x-requested-with": "XMLHttpRequest"}).expects_json() and not build(headers={"x-requested-with": "XMLHttpRequest", "accept": "text/html"}).expects_json()
    assert build(headers={"content-type": "application/json"}).expects_json() and build(headers={"accept": "application/json"}).expects_json() and not build().expects_json()
    assert Request.create("/p", "post", "a=1", {"X-Test": "1"}).header("x-test") == "1"


def test_client_ip_honours_forwarded_for_only_from_trusted_proxies():
    class Config:
        def __init__(self, proxies):
            self.proxies = proxies

        def get(self, key, default=None):
            return self.proxies

    class App:
        def __init__(self, proxies):
            self.config = Config(proxies)

        def make(self, _):
            return self.config

    forwarded = {"x-forwarded-for": "198.51.100.7, 10.0.0.2"}
    assert build(headers=forwarded, client=("10.0.0.1", 1)).ip() == "10.0.0.1"                         # no app: forwarded header ignored
    assert build(headers=forwarded, client=("10.0.0.1", 1), app=App(["10.0.0.0/8"])).ip() == "198.51.100.7"
    assert build(headers=forwarded, client=("203.0.113.9", 1), app=App(["10.0.0.0/8"])).ip() == "203.0.113.9"      # untrusted peer cannot spoof
    assert build(headers=forwarded, client=("10.0.0.1", 1), app=App(["not-a-network", "10.0.0.0/8"])).ip() == "198.51.100.7"
    assert build(headers={"x-forwarded-for": "garbage, 10.0.0.2"}, client=("10.0.0.1", 1), app=App(["10.0.0.0/8"])).ip() == "garbage"
    assert build(headers={"x-forwarded-for": "10.0.0.5"}, client=("10.0.0.1", 1), app=App(["10.0.0.0/8"])).ip() == "10.0.0.1"
    assert build(headers=forwarded, client=("10.0.0.1", 1), app=App(None)).ip() == "10.0.0.1"
    assert build(client=None).ip() is None


def test_routing_session_and_validation_state():
    from kitsune.routing.route import Route

    r = build()
    assert r.route() is None and r.route("id", "d") == "d" and not r.route_is("x.*")
    route = Route(["GET"], "/p/{id}", lambda: None).name("p.show")
    r.set_route(route, {"id": 4})
    assert r.route() is route and r.route("id") == 4 and r.route_params == {"id": 4} and r.route_is("p.*") and not r.route_is("q.*")
    assert not r.has_session() and r.old("x", "d") == "d"
    with pytest.raises(RuntimeError, match="Session store"):
        r.session
    store = {"_old_input": {"x": 1}}

    class FakeSession(dict):
        pass

    r.set_session(FakeSession(store))
    assert r.has_session() and r.old("x") == 1 and r.old() == {"x": 1} and r.session["_old_input"] == {"x": 1}
    empty = build()
    empty.set_session(FakeSession({"_old_input": None}))
    assert empty.old("x", "d") == "d"
    assert r.app is None


async def test_validate_and_user_use_the_application(app):
    from kitsune.validation import ValidationException

    r = build("POST", headers={"content-type": "application/x-www-form-urlencoded"}, body=b"name=Ann", app=app)
    await r.parse()
    assert await r.validate({"name": "required|string"}) == {"name": "Ann"}
    with pytest.raises(ValidationException):
        await r.validate({"email": "required"}, {"email.required": "Need it"}, {"email": "address"})
    assert await r.user() is None
    assert r.app is app
