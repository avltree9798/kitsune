"""Router DSL (groups, resources, names, URLs), middleware pipeline, throttling, CORS and input cleaning."""
import pytest

from kitsune.facades import RateLimiter, Route
from kitsune.http import Request, response
from kitsune.http.exceptions import HttpException


def names(app):
    return {r.name_: r for r in app.make("router").routes if r.name_}


async def test_groups_compose_prefix_name_and_middleware(app, client):
    seen = []

    async def tag(request, nxt, label="a"):
        seen.append(label)
        return await nxt(request)

    app.make("middleware.registry").alias({"tag": tag})
    with Route.prefix("grp").name("grp.").middleware("tag:one"):
        with Route.prefix("inner").name("inner.").middleware("tag:two"):
            Route.get("/x", lambda: {"ok": 1}).name("x")
    assert "grp.inner.x" in names(app)
    r = await client.get_json("/grp/inner/x")
    r.assert_ok().assert_json({"ok": 1})
    assert seen == ["one", "two"]


async def test_fluent_registrar_and_controller_groups(app, client):
    class Things:
        async def index(self):
            return ["a"]

        async def show(self, id: int):
            return {"id": id}

    Route.controller(Things).prefix("things").group(lambda: (Route.get("/", "index"), Route.get("/{id}", "show").where_number("id")))
    (await client.get_json("/things")).assert_json(["a"])
    (await client.get_json("/things/7")).assert_json({"id": 7})          # annotation casts the string to int
    (await client.get_json("/things/seven")).assert_not_found()


async def test_resource_routes_names_and_trimming(app, client):
    class Photos:
        async def index(self): return "index"
        async def create(self): return "create"
        async def store(self): return "store"
        async def show(self, photo): return f"show {photo}"
        async def edit(self, photo): return f"edit {photo}"
        async def update(self, photo): return f"update {photo}"
        async def destroy(self, photo): return f"destroy {photo}"

    Route.resource("photos", Photos).except_("create", "edit")
    Route.resource("galleries.photos", Photos, only=["index", "show"])
    n = names(app)
    assert {"photos.index", "photos.store", "photos.show", "photos.update", "photos.destroy"} <= set(n) and "photos.create" not in n
    assert n["galleries.photos.show"].uri == "/galleries/{gallery}/photos/{photo}"
    assert (await client.get("/photos/3")).text == "show 3"
    assert (await client.patch("/photos/3")).text == "update 3" and (await client.put("/photos/3")).text == "update 3"
    assert (await client.delete("/photos/3")).text == "destroy 3"


def test_url_generation_with_params_query_and_missing_parameters(app):
    assert app.make("url").route("user.posts", {"user": 5}) == "/users/5/posts"
    assert app.make("url").route("user.posts", {"user": 5, "post": 9, "page": 2}) == "/users/5/posts/9?page=2"
    assert app.make("url").route("dashboard", absolute=True) == "http://localhost:8000/dashboard"
    with pytest.raises(ValueError, match="Missing required parameter"):
        app.make("router").url("user.posts", {})
    with pytest.raises(KeyError):
        app.make("router").url("nope")


async def test_redirect_view_and_fallback_routes(app, client):
    Route.redirect("/old", "/", 301)
    Route.fallback(lambda: response.json({"fallback": True}, 404))
    (await client.get("/old")).assert_status(301)
    (await client.get_json("/totally/unknown")).assert_status(404).assert_json({"fallback": True})


async def test_decorator_form_and_return_value_conversion(app, client):
    @Route.get("/dec")
    async def dec():
        return ({"made": True}, 201, {"X-Test": "yes"})

    r = await client.get_json("/dec")
    r.assert_created().assert_json({"made": True})
    assert r.headers["x-test"] == "yes"
    Route.get("/none", lambda: None)
    Route.get("/text", lambda: "plain")
    assert (await client.get("/none")).text == "" and (await client.get("/text")).text == "plain"


async def test_dependency_injection_into_route_closures(app, client):
    class Greeter:
        def greet(self): return "hi"

    app.singleton(Greeter)
    Route.get("/unresolvable", lambda mystery: mystery)
    Route.get("/di2", lambda request, greeter: {"m": greeter.greet(), "p": request.path()})
    app.bind("greeter", lambda c: c.make(Greeter))
    (await client.get_json("/di2")).assert_json({"m": "hi", "p": "di2"})
    (await client.get_json("/unresolvable")).assert_status(500)       # a clear server error, never a silent wrong answer


async def test_throttle_middleware_limits_and_sets_headers(app, client):
    Route.get("/limited", lambda: {"ok": True}).middleware("throttle:2,1")
    (await client.get_json("/limited")).assert_ok()
    r = await client.get_json("/limited")
    r.assert_ok()
    assert r.headers["x-ratelimit-remaining"] == "0"
    blocked = await client.get_json("/limited")
    blocked.assert_status(429)
    assert int(blocked.headers["retry-after"]) >= 1 and blocked.json("message") == "Too Many Attempts."


async def test_named_rate_limiter(app, client):
    from kitsune.http.middleware import Limit

    RateLimiter.for_("tiny", lambda request: Limit.per_minute(1).by("everyone"))
    Route.get("/named", lambda: "x").middleware("throttle:tiny")
    (await client.get("/named")).assert_ok()
    (await client.get("/named")).assert_status(429)


async def test_cors_preflight_and_simple_requests(client):
    pre = await client.request("OPTIONS", "/api/ping", headers={"Origin": "https://app.example", "Access-Control-Request-Method": "POST"})
    pre.assert_status(204)
    assert pre.headers["access-control-allow-origin"] == "*" and pre.headers["access-control-allow-methods"] == "POST"
    simple = await client.get_json("/api/ping", headers={"Origin": "https://app.example"})
    assert simple.headers["access-control-allow-origin"] == "*"
    web = await client.get("/", headers={"Origin": "https://app.example"})          # path not in cors.paths
    assert "access-control-allow-origin" not in web.headers


async def test_input_is_trimmed_and_empty_strings_become_null(app, client):
    @Route.post("/echo")
    async def echo(request: Request):
        return {"name": request.input("name"), "pw": request.input("password"), "empty": request.input("empty", "DEFAULT"), "nested": request.input("a.b")}

    r = await client.post_json("/echo", {"name": "  Ann  ", "password": "  keep  ", "empty": "", "a": {"b": " x "}})
    r.assert_json({"name": "Ann", "pw": "  keep  ", "empty": None, "nested": "x"})     # passwords are never trimmed


async def test_form_input_with_brackets_files_and_method_spoofing(app, client):
    @Route.match(["PUT"], "/spoof")
    async def spoof(request: Request):
        up = request.file("doc")
        return {"method": request.method, "tags": request.input("tags"), "user": request.input("user.name"),
                "file": [up.filename, up.size] if up else None}

    r = await client.post("/spoof", data={"_method": "PUT", "tags[]": ["a", "b"], "user[name]": "Z"},
                          files={"doc": ("report.txt", b"hello", "text/plain")}, headers={"Accept": "application/json"})
    r.assert_ok().assert_json({"method": "PUT", "tags": ["a", "b"], "user": "Z", "file": ["report.txt", 5]})


async def test_malformed_and_oversized_input_is_handled_not_crashed(client, app):
    @Route.post("/body")
    async def body(request: Request):
        return {"keys": sorted(request.all())}

    bad = await client.request("POST", "/body", headers={"Content-Type": "application/json", "Accept": "application/json"}, content=b"{not json")
    bad.assert_ok().assert_json({"keys": []})                                       # unparseable JSON is just an empty body
    deep = "a" + "[b]" * 500 + "=1"
    r = await client.request("POST", "/body", headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, content=deep.encode())
    r.assert_ok()


async def test_http_exceptions_render_json_and_html_error_pages(app, client):
    from kitsune.http import abort

    Route.get("/teapot", lambda: abort(418, "short and stout"))
    (await client.get_json("/teapot")).assert_status(418).assert_json({"message": "short and stout"})
    html = await client.get("/teapot")
    html.assert_status(418).assert_see("short and stout")


async def test_custom_exception_renderer_via_with_exceptions(app, client):
    class Odd(Exception):
        pass

    app.make("exception.handler").render(Odd, lambda exc, request: response.json({"odd": str(exc)}, 409))
    Route.get("/odd", lambda: (_ for _ in ()).throw(Odd("custom")))
    (await client.get_json("/odd")).assert_status(409).assert_json({"odd": "custom"})


async def test_unhandled_errors_hide_details_unless_debug(app, client):
    Route.get("/boom", lambda: 1 / 0)
    r = await client.get_json("/boom")
    r.assert_status(500)
    assert "ZeroDivisionError" in r.json("exception")                   # fixture app runs with debug on
    app.make("config").set("app.debug", False)
    r = await client.get_json("/boom")
    r.assert_status(500).assert_exact_json({"message": "Server Error"})
    assert "ZeroDivisionError" not in (await client.get("/boom")).text
