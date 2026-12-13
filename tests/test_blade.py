"""Blade: echoes, conditionals, loops, layouts, sections, stacks, includes and the smaller directives."""
import pytest
from markupsafe import Markup

from kitsune.validation.message_bag import MessageBag
from kitsune.view.blade.errors import BladeRenderError, BladeSyntaxError, UndefinedVariable


@pytest.fixture
def views(app, tmp_path):
    root = tmp_path / "views"
    root.mkdir()
    blade = app.make("view").blade
    blade.paths = [root]
    blade.cache_path = tmp_path / "compiled"

    class Views:
        def write(self, name: str, source: str) -> None:
            target = root / (name.replace(".", "/") + ".blade.html")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)

        def render(self, name: str, /, **data) -> str:
            return app.make("view").render(name, data)

        def run(self, source: str, /, **data) -> str:
            self.write("scratch", source)
            return self.render("scratch", **data)

    return Views()


def test_echoes_escape_and_raw_output_does_not(views):
    assert views.run("{{ name }}|{!! name !!}|{{ n + 1 }}|{{ none }}|{{ 'a' if flag else 'b' }}", name="<b>&\"'", n=1, none=None, flag=True) == "&lt;b&gt;&amp;&quot;&#x27;|<b>&\"'|2||a"
    assert views.run("{{ {'a': {'b': 1}}['a']['b'] }} {{ '}}' }}") == "1 }}"
    assert views.run("{{-- a comment {{ x }} --}}kept") == "kept"
    assert views.run("@{{ name }} and @@if and user@example.com and @media screen") == "{{ name }} and @if and user@example.com and @media screen"
    assert views.run("@verbatim {{ raw }} @if @endverbatim!") == " {{ raw }} @if !"
    assert views.run("{{ m }}", m=Markup("<i>ok</i>")) == "<i>ok</i>"


def test_conditionals(views):
    template = "@if(n > 5)big@elseif(n > 2)mid@else small@endif|@unless(n > 5)u@endunless|@isset(user.name)set@else unset@endisset|@empty(items)none@endempty"
    assert views.run(template, n=9, user=type("U", (), {"name": "x"})(), items=[]) == "big||set|none"
    assert views.run(template, n=3, user=None, items=[1]) == "mid|u| unset|"
    assert views.run("@isset(missing)yes@else no@endisset") == " no"
    assert views.run("@switch(n)@case(1)one@break@case(2, 3)few@break@default other@endswitch", n=3) == "few"
    assert views.run("@switch(n)@case(1)one@break@default other@endswitch", n=9) == " other"
    assert views.run("@production prod@else dev@endproduction|@env('testing')t@endenv|@env(['x', 'testing'])t@endenv") == " dev|t|t"


def test_loops_and_the_loop_variable(views):
    assert views.run("@foreach(items as item){{ loop.iteration }}/{{ loop.count }}:{{ item }}{{ ',' if not loop.last else '' }}@endforeach", items=["a", "b", "c"]) == "1/3:a,2/3:b,3/3:c"
    assert views.run("@foreach(d as k => v){{ k }}={{ v }};@endforeach", d={"x": 1, "y": 2}) == "x=1;y=2;"
    assert views.run("@foreach(items as k => v){{ k }}={{ v }};@endforeach", items=["a", "b"]) == "0=a;1=b;"
    assert views.run("@foreach(item in items){{ item }}@endforeach", items=[1, 2]) == "12"
    assert views.run("@foreach(items as item)@if(loop.first)F@endif@if(loop.even)e@endif@if(loop.odd)o@endif{{ loop.remaining }}@endforeach", items=[1, 2, 3]) == "Fo2e1o0"
    nested = "@foreach(rows as row)[{{ loop.iteration }}@foreach(row as cell){{ loop.parent.iteration }}.{{ loop.iteration }}.{{ loop.depth }} @endforeach{{ loop.iteration }}]@endforeach"
    assert views.run(nested, rows=[[1, 2], [3]]) == "[11.1.2 1.2.2 1][22.1.2 2]"
    assert views.run("@forelse(items as item){{ item }}@empty none@endforelse", items=[]) == " none"
    assert views.run("@forelse(items as item){{ item }}@empty none@endforelse", items=[1, 2]) == "12"
    assert views.run("@foreach(rows as row)@forelse(row as c){{ c }}@empty -@endforelse{{ loop.iteration }}@endforeach", rows=[[1], []]) == "11 -2"
    assert views.run("@for(i in range(3)){{ i }}@endfor") == "012"
    assert views.run("@php(n = 0)@while(n < 3){{ n }}@php(n += 1)@endwhile") == "012"
    assert views.run("@foreach(items as item)@continue(item == 2)@break(item == 4){{ item }}@endforeach", items=[1, 2, 3, 4, 5]) == "13"
    assert views.run("@foreach(items as item)@if(item == 1)@continue@endif{{ item }}@endforeach", items=[1, 2]) == "2"
    assert views.run("@foreach(gen as item){{ item }}@endforeach", gen=(i for i in range(3))) == "012"
    assert views.run("@foreach(missing as item){{ item }}@endforeach", missing=None) == ""


def test_php_blocks_use_and_inject(views):
    assert views.run("@php\n    total = sum(prices)\n    label = 'T'\n@endphp{{ label }}={{ total }}", prices=[1, 2]) == "T=3"
    assert views.run("@use('math.sqrt'){{ sqrt(16) }}") == "4.0"
    assert views.run("@use('math'){{ math.pi > 3 }}") == "True"
    assert views.run("@use('collections.OrderedDict', 'OD'){{ len(OD([('a', 1)])) }}") == "1"
    assert views.run("@inject('c', 'collections.OrderedDict'){{ len(c) }}") == "0"


def test_layouts_sections_and_stacks(views):
    views.write("layout", "<title>@yield('title', 'Default')</title>[@yield('body')]@hasSection('side')S@endif@sectionMissing('nope')M@endif"
                          "@section('nav')base-nav@show|@stack('js')|@stack('empty', 'nothing')")
    views.write("page", "@extends('layout')@section('title', 'Home')@section('body')<p>{{ who }}</p>@endsection@section('nav')child+@parent@endsection"
                        "@push('js')a@endpush@push('js')b@endpush@prepend('js')first@endprepend")
    assert views.render("page", who="<x>") == "<title>Home</title>[<p>&lt;x&gt;</p>]Mchild+base-nav|firstab|nothing"
    views.write("bare", "@extends('layout')@section('side')x@endsection@section('nav')only child@overwrite@section('body')1@endsection@section('body')2@append")
    assert views.render("bare") == "<title>Default</title>[12]SMonly child||nothing"
    views.write("grand", "@extends('page')@section('title', 'Grand')")
    assert views.render("grand", who="w").startswith("<title>Grand</title>")
    views.write("plain", "@yield('x', 'fallback')")
    assert views.render("plain") == "fallback"
    views.write("yields", "@section('a')A@endsection[@yield('a')]@section('b')B@stop@section('c')C@show")
    assert views.render("yields") == "[A]C"


def test_includes_each_once_and_stacks_across_views(views):
    views.write("partials.item", "<li>{{ item }}</li>")
    views.write("partials.empty", "<li>none</li>")
    views.write("partials.pushing", "@pushOnce('js', 'lib')LIB@endPushOnce@once ONCE @endonce[{{ label }}]")
    assert views.run("@include('partials.item', {'item': 'x'})") == "<li>x</li>"
    assert views.run("@foreach(items as item)@include('partials.item')@endforeach", items=[1, 2]) == "<li>1</li><li>2</li>"
    assert views.run("@include('partials.item', {'item': 'x'})@includeIf('nope')@includeIf('partials.item', {'item': 'y'})") == "<li>x</li><li>y</li>"
    assert views.run("@includeWhen(go, 'partials.item', {'item': 'w'})@includeUnless(go, 'partials.item', {'item': 'u'})", go=True) == "<li>w</li>"
    assert views.run("@includeFirst(['nope', 'partials.item'], {'item': 'f'})") == "<li>f</li>"
    with pytest.raises(Exception, match="None of the views"):
        views.run("@includeFirst(['nope', 'nada'])")
    assert views.run("@each('partials.item', items, 'item')", items=["a", "b"]) == "<li>a</li><li>b</li>"
    assert views.run("@each('partials.item', items, 'item', 'partials.empty')", items=[]) == "<li>none</li>"
    assert views.run("@each('partials.item', items, 'item', 'raw <text>')", items=[]) == "raw &lt;text&gt;"
    assert views.run("@each('partials.item', items, 'item')", items=[]) == ""
    assert views.run("@each('partials.item', d, 'item')", d={"k": "v"}) == "<li>v</li>"
    assert views.run("@include('partials.pushing', {'label': 1})@include('partials.pushing', {'label': 2})|@stack('js')") == " ONCE [1][2]|LIB"


def test_a_blade_view_can_include_a_jinja_view(app, views, tmp_path):
    (tmp_path / "jinja").mkdir()
    (tmp_path / "jinja" / "shared.html").write_text("<b>{{ label }}</b>")
    app.make("view")._base_loader.loaders.append(__import__("jinja2").FileSystemLoader(str(tmp_path / "jinja")))
    assert views.run("@include('shared', {'label': 'jinja'})") == "<b>jinja</b>"


def test_authorisation_csrf_and_small_directives(views):
    assert views.run("@auth yes@else no@endauth|@guest g@endguest") == " no| g"
    assert views.run("@csrf|@method('PUT')").endswith('<input type="hidden" name="_method" value="PUT">')
    assert views.run("@json(data)", data={"a": "<b>&'", "n": [1, None]}) == '{"a":"\\u003cb\\u003e\\u0026\'","n":[1,null]}'
    assert views.run("<i @class(['a', {'b': on, 'c': off}, 'a'])>", on=True, off=False) == '<i class="a b">'
    assert views.run("<i @class(['', None])>") == "<i >"
    assert views.run("<i @style(['color: red', {'x: y': on, 'z: w': off}])>", on=True, off=False) == '<i style="color: red; x: y;">'
    assert views.run("<i @style([])>") == "<i >"
    assert views.run("<input @checked(a) @selected(b) @disabled(c) @readonly(d) @required(e)>", a=True, b=False, c=True, d=False, e=True) == "<input checked  disabled  required>"
    assert views.run("@lang('messages.x')") != ""
    assert views.run("@dump(1)") == "<pre>1</pre>"
    with pytest.raises(Exception, match="dd"):
        views.run("@dd(1)")


def test_errors_bag(views):
    bag = MessageBag({"email": ["Bad email"]})
    assert views.run("@error('email')<b>{{ message }}</b>@enderror@error('name')x@enderror", errors=bag) == "<b>Bad email</b>"
    assert views.run("@error('email')x@enderror", errors=None) == ""


def test_compile_errors_say_where(views):
    for source, fragment in (("@if(x)\nunclosed", "never closed"), ("@endif", "does not match"), ("{{ ", "never closed"), ("{{-- x", "Unterminated comment"), ("{!! x", "Unterminated echo"),
                             ("@if(1 +)x@endif", "Invalid Python"), ("@if(x", "parentheses"), ("@foreach(items)@endforeach", "expects"), ("@php", "never closed"), ("@php\nx = 1", "never closed"),
                             ("@verbatim x", "never closed"), ("@continue", "inside a loop"), ("@case(1)", "inside @switch"), ("@default", "inside @switch"), ("@parent", "inside a @section"),
                             ("@include", "view name"), ("@section", "takes a name"), ("@extends('a')@extends('b')", "only one layout"), ("@else", "not valid here"), ("@if()x@endif", "needs a"),
                             ("@includeWhen(1)", "condition"), ("@error", "name of a field"), ("@pushIf(1)", "condition"), ("@inject('a')", "variable name"), ("@use", "dotted path"),
                             ("@includeIf", "view name"), ("@includeUnless(1)", "condition"), ("@includeFirst", "list of view"), ("@each('a')", "takes a view"), ("@for(i)@endfor", "Python loop"),
                             ("@php(x = )", "Invalid Python"), ("@php\nx = (\n@endphp", "Invalid Python"), ("{{ }}", "needs")):
        with pytest.raises(BladeSyntaxError, match=fragment):
            views.run(source)
    with pytest.raises(BladeSyntaxError) as raised:
        views.run("line one\n\n@if(x)\n")
    assert raised.value.line == 3 and raised.value.template == "scratch"


def test_render_errors_name_the_view_and_line(views):
    with pytest.raises(UndefinedVariable, match=r"Undefined variable \[missing\]"):
        views.run("{{ missing }}")
    with pytest.raises(BladeRenderError, match=r"ZeroDivisionError.*view \[scratch\] line 3"):
        views.run("one\ntwo\n{{ 1 / 0 }}")
    with pytest.raises(FileNotFoundError):
        views.render("not.there")
    views.write("loop_a", "@extends('loop_b')")
    views.write("loop_b", "@extends('loop_a')")
    with pytest.raises(Exception, match="too deeply"):
        views.render("loop_a")
    views.write("missing_layout", "@extends('nowhere')")
    with pytest.raises(FileNotFoundError, match="Layout"):
        views.render("missing_layout")
    assert views.run("{{ max }}", max=7) == "7"                                                         # a variable beats a builtin of the same name
    assert views.run("{{ len('abc') }}") == "3"
    assert views.run("{{ route is not None }}") == "True"                                                # the view helpers are available


def test_directives_can_be_extended(app, views):
    blade = app.make("view").blade
    blade.directive("shout", lambda args: f"__out.append(__rt.e(str({args}).upper()))")
    blade.directive("nothing", lambda args: "")
    blade.if_("disk", lambda name: name == "local")
    assert views.run("@shout('hi')@nothing") == "HI"
    assert views.run("@disk('local')L@elsedisk('s3')S@else?@enddisk") == "L"
    assert views.run("@disk('x')L@elsedisk('s3')S@else?@enddisk") == "?"
    assert views.run("@disk('s3')L@elsedisk('s3')S@enddisk") == ""


def test_compiled_views_are_cached_on_disk_and_refreshed_when_changed(app, views, tmp_path):
    import os

    views.write("cached", "v1 {{ x }}")
    assert views.render("cached", x=1) == "v1 1"
    blade = app.make("view").blade
    assert len(list((tmp_path / "compiled").glob("*.json"))) == 1
    blade._compiled.clear()
    assert views.render("cached", x=2) == "v1 2"                                                         # read back from the disk cache
    path = blade.find("cached")
    path.write_text("v2 {{ x }}")
    os.utime(path, (path.stat().st_atime + 5, path.stat().st_mtime + 5))
    assert views.render("cached", x=3) == "v2 3"
    assert blade.compile_all() >= 1
    assert blade.clear_compiled() >= 1 and not list((tmp_path / "compiled").glob("*.json"))
    blade.cache_path = None
    blade._compiled.clear()
    assert views.render("cached", x=4) == "v2 4" and blade.clear_compiled() == 0


def test_namespaces_and_the_view_factory(app, views, tmp_path):
    package = tmp_path / "package-views"
    package.mkdir()
    (package / "card.blade.html").write_text("pkg {{ x }}")
    factory = app.make("view")
    factory.add_namespace("pkg", str(package))
    assert factory.exists("pkg::card") and factory.make("pkg::card", {"x": 1}).render() == "pkg 1"
    assert not factory.exists("pkg::nothing") and not factory.blade.exists("nothing")
    assert factory.blade.compile_all() >= 1
    assert str(factory.make("pkg::card", {"x": 2})) == "pkg 2"
