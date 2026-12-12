"""Action preparation, argument injection, model binding and response conversion, called directly."""
import decimal
import typing
import uuid
from typing import Any, Optional

import pytest
from pydantic import BaseModel
from starlette.requests import Request as StarletteRequest

from kitsune.container import BindingResolutionError
from kitsune.http.exceptions import NotFoundHttpException
from kitsune.http.request import Request
from kitsune.http.response import JsonResponse, Response
from kitsune.routing.resolver import ActionInvoker, PreparedAction, to_response
from kitsune.routing.route import Route
from kitsune.validation import FormRequest
from app.models.post import Post


class Service:
    pass


class Abstract:
    pass


class NeedsMissing:
    def __init__(self, thing: "Unresolvable"):
        self.thing = thing


class Unresolvable:
    def __init__(self, required_arg):
        pass


class Invokable:
    def __call__(self):
        return "invoked"


class NotInvokable:
    pass


class Controller:
    def show(self):
        return "shown"


class PlainFormRequest(FormRequest):
    def rules(self):
        return {"name": "required"}

    def authorise(self):
        return True


def request_with(app, route, params=None, body=None):
    request = Request(Request.create("/x", "POST").scope | {"app": app})
    if body:
        request._input = body
    request.set_route(route, params or {})
    return request


def make_route(uri="/p/{id}", action=lambda: None, **fields):
    route = Route(["GET"], uri, action)
    return route


def test_prepare_supports_controllers_invokables_and_callables(app):
    invoker = ActionInvoker(app)
    prepared = invoker.prepare(make_route(action=(Controller, "show")))
    assert isinstance(prepared, PreparedAction) and prepared.method_name == "show" and prepared.fn() == "shown"
    instance = Controller()
    assert invoker.prepare(make_route(action=[instance, "show"])).controller is instance
    assert invoker.prepare(make_route(action=Invokable)).method_name == "__invoke"
    fn = lambda: 1
    assert invoker.prepare(make_route(action=fn)).fn is fn
    with pytest.raises(BindingResolutionError, match="Method \\[nope\\] does not exist"):
        invoker.prepare(make_route(action=(Controller, "nope")))
    with pytest.raises(BindingResolutionError, match="not invokable"):
        invoker.prepare(make_route(action=NotInvokable))
    with pytest.raises(BindingResolutionError, match="Invalid route action"):
        invoker.prepare(make_route(action=123))


async def test_run_awaits_and_converts(app):
    invoker = ActionInvoker(app)

    async def coroutine():
        return {"a": 1}

    for fn, body in ((coroutine, b'{"a":1}'), (lambda: [1], b"[1]")):
        route = make_route(action=fn)
        request = request_with(app, route)
        response = await invoker.run(route, invoker.prepare(route), request)
        assert response.body == body


async def test_bind_models_is_a_noop_without_a_prepared_route_and_runs_once(app, client):
    invoker = ActionInvoker(app)
    post = await Post.create({"title": "Bound", "published": True})
    route = make_route("/p/{post}")
    request = request_with(app, route, {"post": str(post.id)})
    await invoker.bind_models(request)                                          # no prepared action yet
    assert request._bound == {}
    request._prepared = invoker.prepare(make_route(action=lambda post: post))

    async def show(post: Post, other: Optional[Post] = None, note: str = "x"):
        return post

    request._prepared = PreparedAction(show)
    await invoker.bind_models(request)
    assert request._bound["post"].title == "Bound" and "other" not in request._bound and request._models_bound
    request._bound["post"] = "sentinel"
    await invoker.bind_models(request)                                          # second call: nothing re-resolved
    assert request._bound["post"] == "sentinel"
    bare = Request(Request.create("/x").scope | {"app": app})
    await invoker.bind_models(bare)                                             # no route at all


async def test_argument_injection_in_all_its_forms(app, client):
    invoker = ActionInvoker(app)
    app.singleton(Service, lambda c: Service())
    app.singleton("named_thing", lambda c: "named-value")
    post = await Post.create({"title": "Found"})
    route = Route(["GET"], "/p/{post:title}/{n}/{flag}/{uid}/{ratio}/{raw}", lambda: None)
    uid = uuid.uuid4()
    request = request_with(app, route, {"post": "Found", "n": "5", "flag": "yes", "uid": str(uid), "ratio": "1.5", "raw": "txt"}, {"name": "Ann"})
    request.state.websocket = "the-socket"

    def target(request, post: Post, n: int, flag: bool, uid: uuid.UUID, ratio: float, raw: Any, service: Service, named_thing, ws, form: PlainFormRequest,
               starlette: StarletteRequest, optional: Optional[Service] = None, defaulted: Service = None, plain: int = 3, *args, **kwargs):
        return locals()

    got = await invoker.resolve_arguments(target, route, request)
    assert got["request"] is request and got["starlette"] is request and got["post"].id == post.id and got["n"] == 5 and got["flag"] is True
    assert got["uid"] == uid and got["ratio"] == 1.5 and got["raw"] == "txt" and isinstance(got["service"], Service) and got["named_thing"] == "named-value"
    assert got["ws"] == "the-socket" and isinstance(got["form"], PlainFormRequest) and isinstance(got["optional"], Service) and isinstance(got["defaulted"], Service)
    assert "plain" not in got and "args" not in got
    again = await invoker.resolve_arguments(_post_target, route, request)
    assert again["post"] is got["post"]                                                         # an already-bound model is reused
    assert (await invoker.resolve_arguments(_decimal_target, route, request_with(app, route, {"price": "1.5"})))["price"] == "1.5"       # other classes pass through

    from kitsune.http.websocket import WebSocket

    def typed_socket(connection: WebSocket):
        return connection

    assert (await invoker.resolve_arguments(typed_socket, route, request))["connection"] == "the-socket"

    def unresolvable(thing: Unresolvable):
        return thing

    with pytest.raises(BindingResolutionError):
        await invoker.resolve_arguments(unresolvable, route, request)

    def unresolvable_with_default(thing: Unresolvable = None):
        return thing

    assert await invoker.resolve_arguments(unresolvable_with_default, route, request) == {}
    assert await invoker.resolve_arguments(lambda thing=1: thing, route, request) == {}

    def scalar_without_source(count: int):
        return count

    with pytest.raises(BindingResolutionError, match="Unable to resolve parameter \\[count\\]"):
        await invoker.resolve_arguments(scalar_without_source, route, request)
    with pytest.raises(NotFoundHttpException):
        bad = request_with(app, route, {"n": "five"})
        await invoker.resolve_arguments(_int_target, route, bad)


def _int_target(n: int):
    return n


def _post_target(post: Post):
    return post


def _decimal_target(price: "decimal.Decimal"):
    return price


async def test_model_binding_errors_and_plain_models(app, client):
    from pyloquent import Model as PlainModel
    from pyloquent.exceptions import ModelNotFoundException

    invoker = ActionInvoker(app)
    route = make_route("/p/{post}")
    with pytest.raises(ModelNotFoundException):
        await invoker._bind_model(Post, "not-a-number", None)                               # not coercible to the key's type
    with pytest.raises(ModelNotFoundException):
        await invoker._bind_model(Post, "999999", None)                                     # well-formed, but absent
    post = await Post.create({"title": "Plain"})

    class PlainPost(PlainModel):
        __table__ = "posts"
        __primary_key__ = "id"
        id: Optional[int] = None
        title: str = ""

    found = await invoker._bind_model(PlainPost, str(post.id), None)
    assert found.title == "Plain"
    assert (await invoker._bind_model(PlainPost, "Plain", "title")).id == post.id


# ---- response conversion -----------------------------------------------------------------------------------------------------------------------
class Awaitable:
    def to_response(self, request):
        async def make():
            return Response("awaited", 202)

        return make()


class Direct:
    def to_response(self, request):
        return Response("direct", 201)


class Schema(BaseModel):
    a: int = 1


class WithToList:
    def to_list(self):
        return [1]


class Opaque:
    def __json__(self):
        return {"opaque": True}


async def test_to_response_handles_every_return_type(app):
    request = Request.create()
    ready = Response("ready")
    assert await to_response(request, ready) is ready
    assert (await to_response(request, Direct())).status_code == 201 and (await to_response(request, Awaitable())).body == b"awaited"
    r = await to_response(request, ({"a": 1}, 201, {"X-One": "1"}))
    assert r.status_code == 201 and r.headers["x-one"] == "1" and r.body == b'{"a":1}'
    assert (await to_response(request, ({"a": 1}, {"X-Two": "2"}))).headers["x-two"] == "2"
    assert (await to_response(request, ({"a": 1}, {"X-Two": "2"}))).status_code == 200
    assert (await to_response(request, ("body", 404))).status_code == 404
    assert (await to_response(request, (Response("kept", 207), {"X": "1"}))).status_code == 207
    assert (await to_response(request, None)).body == b"" and (await to_response(request, "text")).media_type == "text/html"
    assert (await to_response(request, b"raw")).body == b"raw" and (await to_response(request, bytearray(b"ba"))).body == b"ba"
    for value in ({"a": 1}, [1], 5, 1.5, True, Schema(), WithToList(), Opaque()):
        assert isinstance(await to_response(request, value), JsonResponse)
    assert (await to_response(request, ())).body == b"[]"                                   # an empty tuple is just another (empty) JSON value
