"""Route patterns and URLs, registrar chains, decorators, resources, fallback and dispatch errors."""
import pytest

from kitsune.http.exceptions import MethodNotAllowedHttpException, NotFoundHttpException
from kitsune.http.request import Request
from kitsune.routing.route import Route
from kitsune.routing.router import Router


def test_route_constraints_and_matching():
    r = Route(["GET"], "/a/{n}/{s}/{an}/{u}/{kind}", lambda: None)
    r.where_number("n").where_alpha("s").where_alpha_numeric("an").where_uuid("u").where_in("kind", ["a.b", "c"])
    uid = "123e4567-e89b-12d3-a456-426614174000"
    assert r.match(f"/a/5/abc/x1/{uid}/a.b") == {"n": "5", "s": "abc", "an": "x1", "u": uid, "kind": "a.b"}
    for bad in ("/a/x/abc/x1/%s/c" % uid, "/a/5/ab1/x1/%s/c" % uid, "/a/5/abc/x_/%s/c" % uid, "/a/5/abc/x1/nope/c", "/a/5/abc/x1/%s/aXb" % uid, "/b"):
        assert r.match(bad) is None
    assert r.where("n", r"[0-9]{2}").match(f"/a/5/abc/x1/{uid}/c") is None                          # re-constraining recompiles the pattern


def test_route_fluent_options_optional_parameters_and_defaults():
    r = Route(["GET"], "/x", lambda: None).middleware("a", ["b", "c"]).without_middleware("a").default("lang", "en")
    assert r.middleware_list == ["a", "b", "c"] and r.excluded_middleware == ["a"] and r.defaults == {"lang": "en"}
    optional = Route(["GET"], "/p/{lang?}", lambda: None).default("lang", "en")
    assert optional.match("/p") == {"lang": "en"} and optional.match("/p/fr") == {"lang": "fr"} and optional.match("/p/") == {"lang": "en"}
    glued = Route(["GET"], "/p-{id?}", lambda: None)
    assert glued.match("/p-") == {"id": None} and glued.match("/p-7") == {"id": "7"}
    assert Route(["GET"], "/", lambda: None).match("") == {} and Route(["GET"], "/a", lambda: None).match("a/") == {}
    assert Route(["GET"], "/p/{id}/{slug:title}", lambda: None).binding_fields == {"slug": "title"}
    assert "GET" in repr(Route(["GET"], "/a", lambda: None))


def test_route_url_generation():
    class Keyed:
        def get_route_key(self):
            return "keyed value"

    class PlainKey:
        def get_key(self):
            return 42

    r = Route(["GET"], "/u/{a}/{b}", lambda: None)
    assert r.url({"a": Keyed(), "b": PlainKey()}) == "/u/keyed%20value/42"
    assert r.url({"a": 1, "b": 2, "page": 3, "tags": ["x", "y"]}) == "/u/1/2?page=3&tags=x&tags=y"
    with pytest.raises(ValueError, match="Missing required parameter \\[b\\]"):
        r.url({"a": 1})
    assert Route(["GET"], "/p/{lang?}", lambda: None).url() == "/p" and Route(["GET"], "/", lambda: None).url() == "/"
    assert Route(["GET"], "/p/{lang}", lambda: None).default("lang", "en").url() == "/p/en"
    assert Route(["GET"], "/p/{lang}", lambda: None).default("lang", "en").url({"lang": None}) == "/p/en"
    catch = Route(["GET"], "/files/{path}", lambda: None).where("path", ".*")
    assert catch.url({"path": "a/b c.txt"}) == "/files/a/b%20c.txt"
    assert Route(["GET"], "/f/{x}", lambda: None).url({"x": "a/b"}) == "/f/a%2Fb"                  # without a catch-all constraint slashes are escaped


def test_registrar_chains_decorators_groups_and_resources(app):
    router = Router(app)
    with router.prefix("v1").name("v1.").where("id", "[0-9]+").without_middleware("web") as _:
        router.get("/things/{id}", lambda id: id).name("show")
    route = router.routes[0]
    assert route.uri == "/v1/things/{id}" and route.name_ == "v1.show" and route.wheres == {"id": "[0-9]+"} and route.excluded_middleware == ["web"]

    chain = router.middleware("auth").prefix("adm")
    registered = chain.get("/dash", lambda: "d")
    assert registered.uri == "/adm/dash" and registered.middleware_list == ["auth"] and chain.middleware(["x"]) is chain
    assert chain.any("/anything", lambda: 1).methods and set(chain.match(["get", "post"], "/m", lambda: 1).methods) == {"GET", "POST", "HEAD"}
    chain.view("/v", "welcome")
    chain.redirect("/r", "/dash")
    resource = chain.resource("photos", ["index"], only=["index"])
    assert "adm/photos" in [r.uri.strip("/") for r in router.routes] or any(r.uri == "/adm/photos" for r in router.routes)
    assert list(resource.routes) == ["index"]
    with pytest.raises(AttributeError):
        chain.nonsense

    @router.middleware("web").get("/decorated")
    def decorated():
        return "yes"

    assert decorated() == "yes"
    decorated_route = next(r for r in router.routes if r.uri == "/decorated")
    assert decorated_route.middleware_list == ["web"]

    @router.get("/plain-decorator")
    def plain():
        return "p"

    assert any(r.uri == "/plain-decorator" for r in router.routes)

    @router.websocket("/ws/{room}")
    async def socket(ws, room):
        return None

    assert any(r.methods == ["WEBSOCKET"] for r in router.routes)
    router.prefix("g").controller(object).group(lambda: router.get("/in-group", lambda: 1))
    assert any(r.uri == "/g/in-group" for r in router.routes)


def test_group_accepts_a_route_file_and_nested_attribute_forms(app, tmp_path):
    router = Router(app)
    file = tmp_path / "routes.py"
    file.write_text("from kitsune.facades import Route\n")
    file.write_text("from kitsune.facades import Route\nRoute.get('/from-file', lambda: 1)\n")
    router.group({"prefix": "files"}, str(file))                                                 # runs the file inside the group; facade routes go to the app router
    router.group(lambda: router.get("/bare", lambda: 1))
    assert any(r.uri == "/bare" for r in router.routes)


def test_resources_fallback_and_url_helpers(app):
    router = Router(app)
    registration = router.resource("posts.comments", "Ctl", parameters={"posts": "post"}, names={"index": "custom.index"})
    uris = {a: r.uri for a, r in registration.routes.items()}
    assert uris["index"] == "/posts/{post}/comments" and uris["show"] == "/posts/{post}/comments/{comment}" and registration.routes["index"].name_ == "custom.index"
    registration.only(["index", "show"], "update").except_("update", ["nothing"]).middleware("auth").names({"show": "c.show", "missing": "x"})
    assert sorted(registration.routes) == ["index", "show"] and registration.routes["show"].name_ == "c.show" and registration.routes["show"].middleware_list == ["auth"]
    assert len([r for r in router.routes]) == 2
    api = router.api_resource("tags", "Ctl", except_=["destroy"])
    assert sorted(api.routes) == ["index", "show", "store", "update"]
    assert router._param_name("blog-posts", None) == "blog_post" and router._param_name("posts", {"posts": "p"}) == "p"
    router._remove(registration.routes["index"])
    router._remove(registration.routes["index"])                                                    # removing twice is harmless

    with router.middleware("g"):
        fallback = router.fallback(lambda: "nope")
    assert fallback.middleware_list == ["g"] and fallback.wheres == {"__fallback__": ".*"} and router._fallback is fallback
    router.get("/named", lambda: 1).name("named")
    assert router.has_route("named") and not router.has_route("zzz") and router.url("named") == "/named" and "named" in router.named_routes()
    with pytest.raises(KeyError, match="Route \\[zzz\\] not defined"):
        router.url("zzz")


def test_find_reports_not_found_and_method_not_allowed(app):
    router = Router(app)
    router.get("/only-get", lambda: 1)
    router.post("/only-get", lambda: 2)
    router.websocket("/sock", lambda ws: None)
    router.get("/other", lambda: 3)
    assert router.find(Request.create("/only-get", "POST"))[0].methods == ["POST"]
    with pytest.raises(MethodNotAllowedHttpException) as e:
        router.find(Request.create("/only-get", "DELETE"))
    assert e.value.allowed == ["GET", "HEAD", "POST"]
    with pytest.raises(MethodNotAllowedHttpException) as e:
        router.find(Request.create("/other", "OPTIONS"))
    assert e.value.allowed == ["GET", "HEAD", "OPTIONS"]
    with pytest.raises(NotFoundHttpException):
        router.find(Request.create("/missing"))
    with pytest.raises(NotFoundHttpException):
        router.find(Request.create("/sock"))                                                     # websocket routes are invisible to plain HTTP
    assert router.find_websocket(Request.create("/sock"))[0].methods == ["WEBSOCKET"]
    with pytest.raises(NotFoundHttpException):
        router.find_websocket(Request.create("/other"))
    router.fallback(lambda: "fb")
    assert router.find(Request.create("/missing"))[0].uri == "/{__fallback__}"
    assert router.find(Request.create("/other", "POST"))[0].uri == "/{__fallback__}"                # the fallback answers every method it lists
