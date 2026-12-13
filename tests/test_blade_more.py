"""The remaining Blade directives and edge cases."""
import pytest

from kitsune.view.blade.errors import BladeError, BladeSyntaxError
from kitsune.view.blade.runtime import Loop, Runtime, Undefined, is_undefined, run_sync
from test_blade import views  # noqa: F401


def test_branches_of_auth_guest_and_gate_blocks(app, views):
    gate = app.make("gate")
    gate.define("one", lambda user=None, thing=None: thing == 1)
    gate.define("two", lambda user=None, thing=None: thing == 2)
    assert views.run("@auth a@elseauth('api') b@elseguest c@endauth") == " c"
    assert views.run("@guest g@elseauth h@endguest") == " g"
    assert views.run("@guest g@elseguest h@endguest") == " g"
    assert views.run("@can('one', 1)A@elsecan('two', 2)B@else C@endcan|@can('one', 5)A@elsecan('two', 2)B@endcan", ) == "A|B"
    assert views.run("@can('one', 5)A@elsecan('two', 5)B@endcan") == ""
    assert views.run("@cannot('one', 1)A@elsecannot('one', 5)B@endcannot|@cannot('one', 5)C@endcannot") == "B|C"
    assert views.run("@canany(['one', 'two'], 2)Y@elsecanany(['one'], 1)Z@else N@endcanany|@canany(['one', 'two'], 9)Y@elsecanany(['one'], 1)Z@else N@endcanany") == "Y|Z"
    assert views.run("@canany(['one'], 9)Y@else N@endcanany") == " N"
    assert run_sync(5) == 5
    with pytest.raises(BladeError, match="waits for I/O"):
        import asyncio

        async def waits():
            await asyncio.sleep(0)

        run_sync(waits())


def test_session_vite_helpers_and_pushes(app, views, tmp_path):
    assert views.run("@session('missing')S@else-@endsession") == "-"
    hot = tmp_path / "hot"
    hot.write_text("http://localhost:5173")
    app.make("vite").use_hot_file(str(hot))
    assert views.run("@vite(['resources/js/app.js'])") == ('<script type="module" src="http://localhost:5173/@vite/client"></script>'
                                                           '<script type="module" src="http://localhost:5173/resources/js/app.js"></script>')
    views.write("stacks", "@pushIf(on, 'x')A@endPushIf@pushIf(off, 'x')B@endPushIf@prependOnce('x', 'p')P@endPrependOnce@prependOnce('x', 'p')Q@endPrependOnce@pushOnce('x')O@endPushOnce|@stack('x')")
    assert views.render("stacks", on=True, off=False) == "|PAO"


def test_switch_edges_and_loop_controls(views):
    assert views.run("@switch(n)@case(1)a@case(2)b@default c@endswitch", n=2) == "b"
    assert views.run("@switch(n)@case(1)a@default c@endswitch", n=2) == " c"
    assert views.run("@switch(n)@case(1)a@endswitch", n=1) == "a"
    assert views.run("@switch(n)@endswitch", n=1) == ""
    for source, fragment in (("@switch(n)@case@endswitch", "needs a value"), ("@foreach@endforeach", "needs a loop"), ("@continue", "inside a loop"), ("@props('x')", "list of names"),
                             ("@props([1])", "string literals"), ("@props({1: 2})", "string literals"), ("@pushIf(1)", "condition and a stack"), ("@case(1)", "inside @switch"),
                             ("@include('a', 1, 2)", "view name"), ("@endforeach", "does not match"), ("@section('a', 'b', 'c')", "takes a name"), ("@elseif(1)", "not valid")):
        with pytest.raises(BladeSyntaxError, match=fragment):
            views.run(source, n=1)
    with pytest.raises(BladeSyntaxError, match="Invalid arguments"):
        views.run("@include('a', ==)")


def test_runtime_helpers():
    undefined = Undefined("thing")
    assert not undefined and is_undefined(undefined) and repr(undefined) == "<undefined thing>" and not is_undefined(1)
    for attempt in (str, len, iter, lambda u: u.attribute, lambda u: u[0], lambda u: u(), lambda u: u + 1):
        with pytest.raises(NameError):
            attempt(undefined)
    loop = Loop(3, 1, None)
    loop.index = 2
    assert loop.last and loop.iteration == 3 and loop.remaining == 0 and not loop.even and loop.odd and not loop.first
    assert Runtime.s(None) == "" and Runtime.s("a<") == "a<" and Runtime.e(None) == "" and Runtime.e("<") == "&lt;"
    assert Runtime.isset(lambda: [][0]) is False and Runtime.isset(lambda: None) is False and Runtime.isset(lambda: 0) and Runtime.empty(lambda: [][0]) and not Runtime.empty(lambda: [1])
    assert Runtime.class_attribute("a b") == 'class="a b"' and Runtime.style_attribute("x: y;") == 'style="x: y;;"'.replace(";;", ";")
    assert Runtime.dump("a", 1) == "<pre>&#x27;a&#x27;\n1</pre>" or Runtime.dump("a", 1) == "<pre>&#39;a&#39;\n1</pre>"


def test_odd_corners(app, views, tmp_path):
    from datetime import date

    assert views.run("@php\n@endphp@php (x = 1){{ x }}") == "1"
    assert views.run("@switch(n)@default x@endswitch", n=1) == " x"
    assert views.run("@forelse(a as b)x@endforelse", a=[1, 2]) == "xx"
    assert views.run('{{ "a\\"b" }}') == 'a&quot;b'
    with pytest.raises(BladeSyntaxError, match="never closed"):
        views.run("{{ 'x }}")
    with pytest.raises(BladeSyntaxError, match="never closed"):
        views.run("</x-c")
    assert views.run("@style(['', 'a: b'])") == 'style="a: b;"'
    assert views.run("@json(d)", d={"when": date(2024, 1, 2), "o": type("O", (), {"to_dict": lambda self: {"k": 1}})(), "x": object}).startswith('{"when":"2024-01-02","o":{"k":1}')
    from kitsune.view.blade.engine import BladeEngine

    with pytest.raises(FileNotFoundError):
        app.make("view").blade.render("never.there", {})
    views.write("components.c", "<c {{ attributes }}/>")
    assert views.run("<x-c ::flag/>") == '<c :flag=""/>'
    app.make("view").blade.component_namespace("pkg", "app.view.components")
    package = tmp_path / "pv" / "components"
    package.mkdir(parents=True)
    (package / "note.blade.html").write_text("<n/>")
    app.make("view").add_namespace("pkg", str(tmp_path / "pv"))
    assert views.run("<x-pkg::note/>") == "<n/>"
    with pytest.raises(Exception, match="a_module_that_is_not_installed"):
        views.run("<x-broken/>")
    (tmp_path / "jinja").mkdir()
    (tmp_path / "jinja" / "jshared.html").write_text("<j>{{ label }}</j>")
    app.make("view")._base_loader.loaders.append(__import__("jinja2").FileSystemLoader(str(tmp_path / "jinja")))
    app.make("view").blade.component("jx", type("Jx", (), {"__init__": lambda self, label="l": setattr(self, "label", label), "render": lambda self: "jshared"}))
    assert views.run('<x-jx label="v"/>') == "<j>v</j>"


async def test_view_commands_and_the_blade_stub(app, views, tmp_path):
    import io

    from kitsune.console.command import Output

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    views.write("a", "{{ 1 }}")
    views.render("a")
    code, out = await run("view:cache")
    assert code == 0 and "1 Blade views cached" in out
    assert list((tmp_path / "compiled").glob("*.json"))
    code, out = await run("view:clear")
    assert code == 0 and "1 removed" in out
    views.write("broken", "@if(")
    code, out = await run("view:cache")
    assert code == 1 and "parentheses" in out
    app.base_path_override = None
    resources = tmp_path / "resources"
    original, original_base = app.resource_path, app.base_path
    app.resource_path = lambda *parts: str(resources.joinpath(*parts))
    app.base_path = lambda *parts: str(tmp_path.joinpath(*parts))
    try:
        code, out = await run("make:view", "admin.dashboard", "--blade")
        created = resources / "views" / "admin" / "dashboard.blade.html"
        assert code == 0 and created.is_file() and "@extends('layouts.app')" in created.read_text() and "Dashboard" in created.read_text()
        assert (await run("make:view", "plain"))[0] == 0 and (resources / "views" / "plain.html").is_file()
    finally:
        app.resource_path, app.base_path = original, original_base
