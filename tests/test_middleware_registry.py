"""Registry configuration, name resolution, ordering, disabling and pipe construction."""
import pytest

from kitsune.http.middleware_registry import MiddlewareRegistry
from kitsune.http.request import Request


class A:
    async def handle(self, request, nxt, *params):
        request.state.trace = [*getattr(request.state, "trace", []), ("A", params)]
        return await nxt(request)


class B:
    def handle(self, request, nxt, *params):                                              # synchronous handle
        request.state.trace = [*getattr(request.state, "trace", []), ("B", params)]
        return nxt(request)


class Terminating:
    def handle(self, request, nxt):
        return nxt(request)

    async def terminate(self, request, response):
        pass


async def function_middleware(request, nxt, *params):
    request.state.trace = [*getattr(request.state, "trace", []), ("fn", params)]
    return await nxt(request)


class Handled:
    def handle(self, request, nxt, *params):
        request.state.trace = [*getattr(request.state, "trace", []), ("instance", params)]
        return nxt(request)


@pytest.fixture
def registry(app):
    return MiddlewareRegistry(app)


def test_global_and_group_configuration(registry):
    registry.use(["a"]).append("b", "c").prepend("z").remove("b")
    assert registry.global_middleware == ["z", "a", "c"]
    registry.group("web", ["w1"]).append_to_group("web", "w2").prepend_to_group("web", "w0").append_to_group("fresh", "f1").prepend_to_group("fresh2", "f0")
    assert registry.groups["web"] == ["w0", "w1", "w2"] and registry.groups["fresh"] == ["f1"] and registry.groups["fresh2"] == ["f0"]
    registry.web(append=["wa"], prepend=["wp"]).api(append=["aa"], prepend=["ap"])
    assert registry.groups["web"] == ["wp", "w0", "w1", "w2", "wa"] and registry.groups["api"][0] == "ap" and registry.groups["api"][-1] == "aa"
    before = list(registry.groups["web"])
    registry.web()
    assert registry.groups["web"] == before
    registry.api()
    registry.priority([A]).append_to_priority(B).prepend_to_priority(Terminating)
    assert registry.priority_list == [Terminating, A, B]
    assert registry.alias({"a": A}) is registry and registry.aliases["a"] is A


def test_names_resolve_through_aliases_groups_dotted_paths_and_callables(registry):
    registry.alias({"a": A, "strpath": "test_middleware_registry.B", "fn": function_middleware})
    registry.group("both", ["a", "strpath:1"]).group("nested", ["both", "fn:x,y"])
    expanded = registry.expand(["nested", "a:p1, p2", "test_middleware_registry.Terminating", A, [B, ["fn"]], Handled()])
    flat = [(t if not hasattr(t, "handle") or isinstance(t, type) else type(t), p) for t, p in expanded]
    assert flat[0] == (A, ()) and flat[1] == (B, ("1",)) and flat[2] == (function_middleware, ("x", "y"))
    assert (A, ("p1", "p2")) in flat and (Terminating, ()) in flat and (B, ()) in flat and (Handled, ()) in flat
    assert flat.count((A, ())) == 1                                                       # `A` given twice with the same parameters runs once
    with pytest.raises(KeyError, match="Middleware \\[unknown\\] is not defined"):
        registry.expand(["unknown"])


async def test_pipes_run_classes_instances_and_functions_in_order(app, registry):
    registry.alias({"fn": function_middleware, "a": A})
    instance = Handled()
    pipes = registry.resolve(["a:1", "fn:2", B, instance, Terminating])
    request = Request(Request.create("/").scope | {"app": app})

    async def destination(req):
        return "done"

    chain = destination
    for pipe in reversed(pipes):
        chain = (lambda p, nxt: (lambda req: p(req, nxt)))(pipe, chain)
    assert await chain(request) == "done"
    assert request.state.trace == [("A", ("1",)), ("fn", ("2",)), ("B", ()), ("instance", ())]
    assert [type(m) for m in request.state.terminable] == [Terminating]


def test_priority_reorders_only_the_prioritised_slots(registry):
    registry.priority([B, A])
    assert [t for t, _ in registry.expand([A, function_middleware, B])] == [B, function_middleware, A]
    registry.priority([])
    assert [t for t, _ in registry.expand([A, function_middleware, B])] == [A, function_middleware, B]


def test_disable_by_alias_class_or_group_and_enable_all(registry):
    registry.alias({"a": A, "b": B}).group("both", ["a", "b"])
    entries = ["a", "b", Handled]
    assert len(registry.resolve(entries)) == 3
    registry.disable("a")
    assert len(registry.resolve(entries)) == 2
    registry.disable("both", Handled)
    assert registry.resolve(entries) == []
    registry.enable_all()
    assert len(registry.resolve(entries)) == 3
    registry.disable()
    assert registry.resolve(entries, route_level=True) == [] and len(registry.resolve(entries)) == 3     # global middleware keep running
    registry.enable_all()
    assert len(registry.resolve(entries, route_level=True)) == 3
