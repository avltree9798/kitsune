"""Volt: single-file components, Livewire's test API, and the make command."""
import io
import json

import pytest

from kitsune.console.command import Output
from kitsune.livewire import Component
from kitsune.livewire.volt import VoltError
from test_blade import views  # noqa: F401
from test_livewire import livewire  # noqa: F401


@pytest.fixture
def volt(app, livewire, tmp_path):
    root = tmp_path / "volt-views"
    root.mkdir()
    app.make("config").set("volt.mount", [str(root)])
    app.make("volt")._cache.clear()

    def write(name: str, source: str) -> None:
        target = root / (name.replace(".", "/") + ".blade.html")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)

    return write


async def test_functional_single_file_components(app, volt, livewire, client):
    volt("tally", """@volt
state(count=0, label="Tally")
rules(label="required|min:2")
locked("label")

def increment(this, by=1):
    this.count += by

async def reset_it(this):
    this.reset("count")

def shout(text):
    return text.upper()

@computed
def doubled(this):
    return this.count * 2

@on("bump")
def bump(this, by=1):
    this.count += by

@mount
def start(this, count=0):
    this.count = int(count)
@endvolt
<div><b>{{ label }}</b>: <i>{{ count }}</i> {{ doubled }}</div>
""")
    manager = app.make("livewire")
    html = await manager.mount("tally", {"count": 4})
    assert "<i>4</i> 8" in html and 'wire:name="tally"' in html
    tally = await (await app.make("livewire").test("tally", {"count": 1})).call("increment", 5)
    tally.assert_set("count", 6).assert_see("6").assert_dont_see("nope")
    await tally.call("reset_it")
    tally.assert_set("count", 0)
    await tally.set("count", 3)
    tally.assert_set("count", 3).assert_has_no_errors()
    with pytest.raises(Exception):
        await tally.set("label", "x")                                                                      # locked
    listener = tally.snapshot["memo"]["listeners"]
    assert listener == {"bump": "bump"}
    await tally.call("bump", 2)
    tally.assert_set("count", 5)
    assert app.make("volt").component("tally") is app.make("volt").component("tally")                      # cached until the file changes


async def test_class_api_and_errors(app, volt, livewire, client):
    volt("classy", """@volt
class Classy(Component):
    title: str = "x"

    def rename(self, to):
        self.title = to
@endvolt
<h1>{{ title }}</h1>""")
    volt("custom", """@volt
class Custom(Component):
    def render(self):
        return "<p>own render</p>"
@endvolt
ignored""")
    classy = await app.make("livewire").test("classy")
    await classy.call("rename", "Y")
    classy.assert_set("title", "Y").assert_see("Y")
    assert "own render" in (await app.make("livewire").test("custom")).html
    volt("lazyone", "@volt\nlazy()\nlisteners(ping='pong')\nstate(n=1)\n\ndef pong(this):\n    this.n += 1\n@endvolt\n<p>{{ n }}</p>")
    cls = app.make("volt").component("lazyone")
    assert cls.lazy is True and cls.event_listeners() == {"ping": "pong"}
    volt("bad-python", "@volt\ndef (:\n@endvolt\n<div/>")
    with pytest.raises(VoltError, match="invalid"):
        app.make("volt").component("bad-python")
    volt("plain-view", "<div>no volt block</div>")
    assert app.make("volt").find("plain-view") is None and app.make("volt").component("plain-view") is None and app.make("volt").component("missing") is None
    with pytest.raises(Exception, match="Unable to find"):
        app.make("livewire").resolve("plain-view")


async def test_volt_in_pages_and_routes(app, volt, views, client):
    volt("hello", "@volt\nstate(name='world')\n@endvolt\n<p id=\"hi\">hello {{ name }}</p>")
    views.write("lw_layout", "<html><body><main>{{ slot }}</main>@livewireScripts</body></html>")
    views.write("with_volt", "<section><livewire:hello /></section>")
    from kitsune.facades import Route, Volt
    from kitsune.view import view

    Route.get("/volt-page", lambda: view("with_volt")).middleware("web")
    assert "hello world" in (await client.get("/volt-page")).text
    Volt.route("/volt-bare", "hello")
    page = (await client.get("/volt-bare")).text
    assert "hello world" in page and "livewire.js" in page and page.startswith("<!doctype html>")
    Volt.route("/volt-laid-out", "hello", layout="lw_layout")
    page = (await client.get("/volt-laid-out")).text
    assert "<main><p" in page and "livewire.js" in page


async def test_livewire_test_helpers(app, livewire, client):
    from test_livewire import Counter, Signup

    counter = await (await app.make("livewire").test(Counter, {"start": 2})).call("increment", 3)
    counter.assert_set("count", 5)
    signup = await app.make("livewire").test(Signup)
    await signup.set("name", "ab")
    await signup.call("save")
    signup.assert_has_errors().assert_has_errors("name", "email")
    with pytest.raises(AssertionError):
        signup.assert_has_no_errors()
    with pytest.raises(AssertionError):
        signup.assert_has_no_errors("name")
    await signup.set("name", "Ada")
    await signup.set("email", "a@b.co")
    await signup.call("save")
    signup.assert_has_no_errors().assert_has_no_errors("name").assert_dispatched("saved").assert_dispatched("saved", name="Ada").assert_not_dispatched("other")
    with pytest.raises(AssertionError):
        signup.assert_dispatched("saved", name="Nobody")
    with pytest.raises(AssertionError):
        signup.assert_not_dispatched("saved")
    with pytest.raises(AssertionError):
        signup.assert_redirect()
    await signup.call("go")
    signup.assert_redirect().assert_redirect("/elsewhere")
    with pytest.raises(AssertionError):
        signup.assert_redirect("/other")
    with pytest.raises(AssertionError):
        counter.assert_set("count", 99)
    with pytest.raises(AssertionError):
        counter.assert_see("not there")
    with pytest.raises(AssertionError):
        counter.assert_dont_see("5")
    await counter.refresh()
    hooked = await app.make("livewire").test("hooked")
    await hooked.set("items", ["a", "b"])
    assert hooked.get("items.1") == "b"


async def test_make_volt(app, tmp_path):
    from kitsune.foundation import Application
    from kitsune.livewire import LivewireServiceProvider

    project = Application.configure(tmp_path / "vp").with_config({"session.driver": "array"}).create()
    project.register(LivewireServiceProvider)

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await project.make("console").run(list(argv), out), out.stream.getvalue()

    assert (await run("make:volt", "counter"))[0] == 0
    file = tmp_path / "vp" / "resources" / "views" / "livewire" / "counter.blade.html"
    assert file.is_file() and "state(count=0)" in file.read_text()
    assert (await run("make:volt", "counter"))[0] == 1 and (await run("make:volt", "counter", "--force"))[0] == 0
    assert (await run("make:volt", "admin.user_list", "--class"))[0] == 0
    nested = tmp_path / "vp" / "resources" / "views" / "livewire" / "admin" / "user-list.blade.html"
    assert "class UserList(Component)" in nested.read_text()
    assert (await run("make:volt", "bad name!"))[0] == 1
    from kitsune.livewire.volt import build_component

    for source in (file.read_text(), nested.read_text()):
        code, _, template = source.partition("@endvolt")
        build_component("generated", code.replace("@volt", "").strip("\n"), template, "generated")
