"""Exceptions, controller middleware, resources, the exception handler, the pipeline and the kernel's post-response work, directly."""
import pytest

from kitsune.http.controller import ControllerMiddleware
from kitsune.http.exceptions import (AuthenticationException, AuthorisationException, HttpException, InvalidSignatureException, MethodNotAllowedHttpException,
                                     NotFoundHttpException, ThrottleRequestsException, TokenMismatchException, abort, abort_if, abort_unless)
from kitsune.http.pipeline import Pipeline
from kitsune.http.request import Request
from kitsune.http.resources import JsonResource, MISSING
from kitsune.http.response import JsonResponse, Response


def test_abort_raises_the_right_exception_for_each_status():
    with pytest.raises(NotFoundHttpException) as e:
        abort(404, "gone", {"X": "1"})
    assert e.value.status_code == 404 and e.value.headers == {"X": "1"}
    with pytest.raises(AuthorisationException) as e:
        abort(403, headers={"X": "2"})
    assert e.value.status_code == 403 and e.value.message == "This action is unauthorised." and e.value.headers == {"X": "2"}
    with pytest.raises(AuthorisationException) as e:
        abort(403)
    assert e.value.headers == {}
    with pytest.raises(HttpException) as e:
        abort(418, "teapot")
    assert e.value.status_code == 418
    abort_if(False, 500)
    abort_unless(True, 500)
    for fn, cond in ((abort_if, True), (abort_unless, False)):
        with pytest.raises(HttpException):
            fn(cond, 400, "bad")
    assert MethodNotAllowedHttpException(["GET", "POST"]).headers == {"Allow": "GET, POST"}
    assert TokenMismatchException().status_code == 419 and ThrottleRequestsException(headers={"Retry-After": "5"}).headers == {"Retry-After": "5"}
    assert InvalidSignatureException().status_code == 403
    auth = AuthenticationException("no", ["web"], "/login")
    assert auth.guards == ["web"] and auth.redirect_to == "/login" and AuthenticationException().guards == []


def test_controller_middleware_only_and_except():
    plain = ControllerMiddleware("auth")
    assert plain.applies_to("index")
    only = ControllerMiddleware("auth").only("store", "update")
    assert only.applies_to("store") and not only.applies_to("index")
    excluded = ControllerMiddleware("auth", except_=["index"])
    assert not excluded.applies_to("index") and excluded.applies_to("show")
    assert ControllerMiddleware("auth").except_("a").applies_to("b") and not ControllerMiddleware("auth").except_("a").applies_to("a")


class Plain(JsonResource):
    def to_dict(self, request):
        return {"id": self.resource["id"], "extra": self.when(self.resource.get("admin"), lambda: "yes", lambda: "no"),
                "hidden": self.when(False, "x"), "shown": self.when(True, "x"), **{"merged": self.merge_when(self.resource.get("m"), {"a": 1, "b": [JsonResource({"z": 1})]})}}


class Unwrapped(Plain):
    wrap = None


def test_json_resources_resolve_conditionals_and_collections():
    request = Request.create()
    assert JsonResource({"a": 1}).resolve(request) == {"a": 1}

    class WithToDict:
        def to_dict(self):
            return {"td": 1}

    assert JsonResource(WithToDict()).resolve(request) == {"td": 1}
    assert JsonResource.when(0, 1) is MISSING and JsonResource.when(0, 1, "d") == "d" and JsonResource.when(0, 1, lambda: "dd") == "dd" and JsonResource.when(1, lambda: "v") == "v"
    assert Plain({"id": 1, "admin": True, "m": True}).resolve(request) == {"id": 1, "extra": "yes", "shown": "x", "a": 1, "b": [{"z": 1}]}
    assert Plain({"id": 1}).resolve(request) == {"id": 1, "extra": "no", "shown": "x"}
    response = Plain({"id": 1}).additional({"meta": 1}).additional({"more": 2}).response(201).to_response(request)
    assert response.status_code == 201 and response.body == b'{"data":{"id":1,"extra":"no","shown":"x"},"meta":1,"more":2}'
    assert Unwrapped({"id": 2}).to_response(request).body == b'{"id":2,"extra":"no","shown":"x"}'
    collection = Plain.collection([{"id": 1}, {"id": 2}])
    assert collection.resolve(request) == [{"id": 1, "extra": "no", "shown": "x"}, {"id": 2, "extra": "no", "shown": "x"}]
    paged = Plain.collection({"data": [{"id": 3}], "meta": {"total": 1}})
    assert paged.resolve(request)[0]["id"] == 3

    class Box:
        def all(self):
            return [{"id": 9}]

    assert Plain.collection(Box()).resolve(request)[0]["id"] == 9
    nested = JsonResource({"inner": Plain.collection([{"id": 5}]), "tuple": ({"a": JsonResource({"b": 1})},)})
    assert nested.resolve(request) == {"inner": [{"id": 5, "extra": "no", "shown": "x"}], "tuple": [{"a": {"b": 1}}]}
    out = collection.additional({"links": 1})
    assert out is collection and out._additional == {"links": 1}


async def test_pipeline_converts_exceptions_per_layer():
    order = []

    async def outer(request, nxt):
        order.append("outer-in")
        response = await nxt(request)
        order.append(f"outer-out:{response}")
        return response

    def sync_pipe(request, nxt):
        order.append("sync")
        return nxt(request)

    async def boom(request, nxt):
        raise ValueError("inside layer")

    async def convert(request, exc):
        return f"converted:{exc}"

    assert await Pipeline(convert).send(1).through([outer, sync_pipe, boom]).then(lambda r: "never") == "converted:inside layer"
    assert order == ["outer-in", "sync", "outer-out:converted:inside layer"]
    assert await Pipeline().send(2).through([]).then(lambda r: r * 5) == 10

    async def async_destination(request):
        return "async-dest"

    assert await Pipeline().send(1).through([]).then(async_destination) == "async-dest"
    with pytest.raises(ValueError):
        await Pipeline().send(1).through([boom]).then(lambda r: r)
    with pytest.raises(KeyError):
        await Pipeline().send(1).then(lambda r: (_ for _ in ()).throw(KeyError("dest")))
    assert await Pipeline(convert).send(1).then(lambda r: (_ for _ in ()).throw(KeyError("dest"))) == "converted:'dest'"


# ---- the exception handler -----------------------------------------------------------------------------------------------------------------------
def request_for(app, path="/", accept=None, session=False, method="GET"):
    request = Request(Request.create(path, method, "", {"accept": accept} if accept else None).scope | {"app": app})
    if session:
        from kitsune.session.store import ArrayHandler, Store

        request.set_session(Store("t", ArrayHandler(120)))
    return request


async def test_handler_renderers_reporters_and_fallbacks(app):
    handler = app.make("exception.handler")
    seen = []

    class Custom(Exception):
        pass

    class Other(Exception):
        pass

    async def async_renderer(exc, request):
        return {"custom": str(exc)}

    handler.render(Custom, async_renderer).render(Other, lambda exc, request: Response("plain", 202)).render(KeyError, lambda exc, request: None)
    handler.report(lambda exc: seen.append(("sync", type(exc).__name__)))

    async def async_reporter(exc):
        seen.append(("async", type(exc).__name__))

    handler.report(async_reporter).dont_report_(Other)
    request = request_for(app)
    r = await handler.render_exception(request, Custom("boom"))
    assert r.status_code == 200 and r.body == b'{"custom":"boom"}'
    r = await handler.render_exception(request, Other())
    assert r.status_code == 202 and ("sync", "Other") not in seen and ("sync", "Custom") in seen and ("async", "Custom") in seen
    assert (await handler.render_exception(request, KeyError("k"))).status_code == 500            # a renderer returning None falls through
    assert not handler.should_report(Other()) and not handler.should_report(NotFoundHttpException()) and handler.should_report(RuntimeError())

    class BrokenLog:
        def error(self, *a, **k):
            raise RuntimeError("log down")

    original = app.make
    app.make = lambda name, *a, **k: BrokenLog() if name == "log" else original(name, *a, **k)
    try:
        await handler.report_exception(RuntimeError("x"))                                          # a failing logger never masks the real error
    finally:
        app.make = original

    def explode(exc, request):
        raise RuntimeError("renderer failed")

    handler.render(ZeroDivisionError, explode)
    fallback = await handler.render_exception(request, ZeroDivisionError())
    assert fallback.status_code == 500 and fallback.body == b'{"message":"Server Error"}'


async def test_handler_renders_each_family_of_error(app, client):
    from pyloquent.exceptions import ModelNotFoundException
    from starlette.exceptions import HTTPException as StarletteHTTPException

    handler = app.make("exception.handler")
    html_request, json_request = request_for(app), request_for(app, accept="application/json")
    cases = [StarletteHTTPException(400, "Invalid multipart data."), StarletteHTTPException(404), StarletteHTTPException(429, headers={"Retry-After": "3"})]
    assert (await handler.render_exception(json_request, cases[0])).body == b'{"message":"Invalid multipart data."}'
    assert (await handler.render_exception(json_request, cases[1])).body == b'{"message":"Not Found"}'
    assert (await handler.render_exception(json_request, cases[2])).headers["retry-after"] == "3"
    from app.models.post import Post

    r = await handler.render_exception(json_request, ModelNotFoundException(Post, 7))
    assert r.status_code == 404 and b"No query results for model [Post] 7" in r.body
    r = await handler.render_exception(json_request, ModelNotFoundException(Post))
    assert b"No query results for model [Post]" in r.body and b"7" not in r.body
    assert (await handler.render_exception(html_request, NotFoundHttpException())).status_code == 404
    assert b"<title>409 | Conflict" in (await handler.render_exception(html_request, HttpException(409, "clash"))).body
    assert b"Error" in (await handler.render_exception(html_request, HttpException(599, "weird"))).body

    app.make("config").set("app.debug", True)
    r = await handler.render_exception(json_request, ValueError("secret detail"))
    assert r.status_code == 500 and b"secret detail" in r.body and b'"trace"' in r.body
    r = await handler.render_exception(json_request, ValueError())
    assert b'"message":"ValueError"' in r.body
    r = await handler.render_exception(html_request, ValueError("<b>x</b>"))
    assert b"&lt;b&gt;x&lt;/b&gt;" in r.body and b"ValueError: &lt;b&gt;x" in r.body
    app.make("config").set("app.debug", False)
    assert (await handler.render_exception(json_request, ValueError("secret detail"))).body == b'{"message":"Server Error"}'
    r = await handler.render_exception(html_request, ValueError("secret detail"))
    assert r.status_code == 500 and b"secret detail" not in r.body


async def test_handler_unauthenticated_and_validation_responses(app):
    from kitsune.facades import Route
    from kitsune.validation.exceptions import ValidationException
    from kitsune.validation.message_bag import MessageBag

    handler = app.make("exception.handler")
    assert (await handler.render_exception(request_for(app, accept="application/json"), AuthenticationException("custom"))).body == b'{"message":"custom"}'
    assert (await handler.render_exception(request_for(app, accept="application/json"), AuthenticationException())).body == b'{"message":"Unauthenticated."}'
    router = app.make("router")
    had_login = router.has_route("login")
    if had_login:
        original_has_route = router.has_route
        router.has_route = lambda name: False if name == "login" else original_has_route(name)
        try:
            assert (await handler.render_exception(request_for(app), AuthenticationException())).status_code == 401
        finally:
            router.has_route = original_has_route
    request = request_for(app, "/secret", session=True)
    r = await handler.render_exception(request, AuthenticationException(redirect_to="/custom-login"))
    assert r.status_code == 302 and r.headers["location"] == "/custom-login" and request.session.get("url.intended").endswith("/secret")
    post = request_for(app, "/secret", session=True, method="POST")
    await handler.render_exception(post, AuthenticationException(redirect_to="/custom-login"))
    assert post.session.get("url.intended") is None                                              # only GET requests are remembered
    anonymous = request_for(app, "/secret")
    assert (await handler.render_exception(anonymous, AuthenticationException(redirect_to="/x"))).headers["location"] == "/x"
    if had_login:
        assert (await handler.render_exception(anonymous, AuthenticationException())).status_code == 302
    else:
        assert (await handler.render_exception(anonymous, AuthenticationException())).status_code == 401
        Route.get("/login", lambda: "login").name("login")
        assert (await handler.render_exception(anonymous, AuthenticationException())).headers["location"].endswith("/login")

    exc = ValidationException(MessageBag({"name": ["required"]}))
    assert (await handler.render_exception(request_for(app, accept="application/json"), exc)).status_code == 422
    assert (await handler.render_exception(request_for(app), exc)).status_code == 422                # no session: still JSON
    with_session = request_for(app, session=True)
    r = await handler.render_exception(with_session, exc)
    assert r.status_code == 302 and with_session.session.get("errors") is None
    exc.redirect_to = "/form"
    assert (await handler.render_exception(request_for(app, session=True), exc)).headers["location"] == "/form"


async def test_handler_uses_an_error_view_when_present(app):
    views = app.make("view")
    handler = app.make("exception.handler")
    html_request = request_for(app)
    r = await handler.render_exception(html_request, HttpException(418, "short and stout"))
    assert r.status_code == 418 and r.body.strip() == b"<h1>Custom 418: short and stout</h1>"
    original = app.make

    class BrokenViews:
        def exists(self, name):
            raise RuntimeError("view engine down")

    app.make = lambda name, *a, **k: BrokenViews() if name == "view" else original(name, *a, **k)
    try:
        assert b"404" in (await handler.render_exception(html_request, NotFoundHttpException())).body        # falls back to the built-in page
    finally:
        app.make = original


async def test_kernel_post_response_work_logs_but_never_raises(app):
    kernel = app.make("kernel")
    request = request_for(app)
    calls = []

    class Terminable:
        async def terminate(self, request, response):
            calls.append("async")

    class SyncTerminable:
        def terminate(self, request, response):
            calls.append("sync")

    class Failing:
        def terminate(self, request, response):
            raise RuntimeError("terminate failed")

    request.state.terminable = [Terminable(), SyncTerminable(), Failing()]
    request.state.deferred = [lambda: calls.append("deferred"), lambda: (_ for _ in ()).throw(RuntimeError("deferred failed"))]
    await kernel.terminate(request, Response("x"))
    assert calls == ["async", "sync", "deferred"]
    original = app.make

    class BrokenLog:
        def error(self, *a, **k):
            raise RuntimeError("log down")

    app.make = lambda name, *a, **k: BrokenLog() if name == "log" else original(name, *a, **k)
    try:
        await kernel.terminate(request, Response("x"))                                             # even a dead logger is survived
    finally:
        app.make = original


async def test_controller_registers_middleware_and_authorises_through_the_gate(app):
    from kitsune.http.context import reset_current_request, set_current_request
    from kitsune.http.controller import Controller

    class Ctl(Controller):
        def __init__(self):
            self.middleware("auth", only=["store"])
            self.middleware("throttle:5", except_=["index"])

    ctl = Ctl()
    assert [m.middleware for m in ctl.get_middleware()] == ["auth", "throttle:5"] and Controller().get_middleware() == []
    app.make("gate").define("see-it", lambda user, thing: thing == "ok")
    request = request_for(app)
    token = set_current_request(request)
    try:
        with pytest.raises(AuthorisationException):
            await ctl.authorise("see-it", "nope")
    finally:
        reset_current_request(token)


def test_resource_collection_includes_paginator_meta():
    page = {"data": [{"id": 1}], "total": 5, "per_page": 1, "current_page": 1}
    body = Plain.collection(page).additional({"links": {}}).to_response(Request.create()).body
    assert b'"meta":{"total":5,"per_page":1,"current_page":1}' in body and b'"links":{}' in body
    assert Plain.collection([{"id": 1}]).to_response(Request.create()).body.startswith(b'{"data":[')
