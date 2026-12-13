"""Livewire: the manager's edges, uploads, models in state, the component toolbox, the routes and the generator."""
import io
import json
from pathlib import Path

import pytest

from kitsune.console.command import Output
from kitsune.livewire import Component, LivewireError
from kitsune.livewire.state import StateError, dehydrate, hydrate
from kitsune.livewire.uploads import PREFIX, TemporaryUploadedFile
from app.models.post import Post
from test_livewire import livewire  # noqa: F401
from test_blade import views  # noqa: F401


class Toolbox(Component):
    title: str = "t"
    tags: list = []
    post: Post | None = None
    when: object = None
    avatar: object = None
    gallery: list = []

    def mount(self, **everything):
        self.title = everything.get("title", "t")

    async def pick(self, key):
        self.post = await Post.find(key)

    def tools(self):
        self.reset("title")
        self.fill({"tags": ["a"]})
        assert self.pull("tags") == ["a"] and self.tags == []
        self.add_error("title", "Bad")
        self.reset_validation("other")
        assert self.errors.has("title")
        self.reset_validation()
        assert not self.errors.has("title")
        self.skip_render()
        self.dispatch("done", to="Other", n=1)

    async def only(self):
        self.title = ""
        await self.validate_only("title", {"title": "required", "other": "required"})

    def render(self):
        return "<div>{{ title }} {{ post.title if post else '-' }}</div>"


class Plain(Component):
    value: int = 1
    note = "kept"

    def render(self):
        return "<p>{{ value }}{{ note }}</p>"


class NoRoot(Component):
    def render(self):
        return "no tags here"


class Gallery(Component):
    avatar: object = None

    async def save(self):
        self.stored = await self.avatar.store("avatars", self._app.make("filesystem").disk())

    def render(self):
        return "<div>{{ avatar.get_client_original_name() if avatar else 'none' }}</div>"


@pytest.fixture
def manager(app, livewire):
    mgr = app.make("livewire")
    for name, cls in (("toolbox", Toolbox), ("plain", Plain), ("no-root", NoRoot), ("gallery", Gallery)):
        mgr.component(name, cls)
    return mgr


async def snap(manager, name, params=None):
    text = await manager.mount(name, params)
    import re
    from html import unescape

    return text, json.loads(unescape(re.search(r'wire:snapshot="([^"]*)"', text).group(1)))


async def test_the_component_toolbox(manager, livewire, client):
    text, snapshot = await snap(manager, "toolbox", {"title": "x", "ignored": 1})
    assert ">x -</" in text
    result = await livewire.update(snapshot, calls=[{"method": "tools"}])
    assert result["effects"]["html"] is None and result["effects"]["dispatches"] == [{"name": "done", "params": {"n": 1}, "to": "Other"}]
    post = await Post.create({"title": "Stored"})
    result = await livewire.update(snapshot, calls=[{"method": "pick", "params": [post.id]}])
    assert "Stored" in result["effects"]["html"] and json.loads(result["snapshot"])["data"]["post"] == {"__m": "app.models.post.Post", "key": post.id}
    again = await livewire.update(json.loads(result["snapshot"]), calls=[{"method": "$refresh"}])
    assert "Stored" in again["effects"]["html"]                                                           # the model is loaded again from its reference
    await post.delete()
    assert (await livewire.update(json.loads(result["snapshot"]), expect=422, calls=[])).status_code == 422
    result = await livewire.update(snapshot, calls=[{"method": "only"}])
    assert "title" in json.loads(result["snapshot"])["memo"]["errors"]
    text, plain = await snap(manager, "plain")
    assert plain["data"] == {"value": 1, "note": "kept"} and ">1kept<" in text
    with pytest.raises(LivewireError, match="root HTML element"):
        await manager.mount("no-root")
    manager.component("typo", type("Typo", (Component,), {"render": lambda self: "livewire.missing-view"}))
    with pytest.raises(FileNotFoundError, match="livewire.missing-view"):
        await manager.mount("typo")
    with pytest.raises(LivewireError, match="not a valid component name"):
        manager.resolve("../etc")
    with pytest.raises(LivewireError, match="Unable to find"):
        manager.resolve("nothing.here")
    assert Component.kebab("UserCard") == "user-card" and Toolbox().component_name == ""
    assert manager.resolve("counter") is not None


class Money:
    def __init__(self, cents):
        self.cents = cents

    def to_state(self):
        return {"cents": self.cents}

    @classmethod
    def from_state(cls, state):
        return cls(state["cents"])


async def test_state_references(app, client):
    wire = dehydrate({"m": Money(5)})
    assert wire == {"m": {"__s": f"{__name__}.Money", "state": {"cents": 5}}}
    assert (await hydrate(wire))["m"].cents == 5
    with pytest.raises(StateError, match="not a class a component may hold"):
        await hydrate(wire, None, ("some.other.package",))
    assert (await hydrate(wire, None, (__name__,)))["m"].cents == 5
    with pytest.raises(StateError, match="not a model"):
        await hydrate({"__m": "pathlib.Path", "key": 1})
    with pytest.raises(StateError, match="no longer exists"):
        await hydrate({"__m": "app.models.post.Post", "key": 999999})
    assert await hydrate([{"a": [1]}], list[dict]) == [{"a": [1]}]
    assert await hydrate({"a": "1"}, dict[str, int]) == {"a": 1}


async def test_uploads(app, manager, livewire, client, tmp_path):
    uploads = manager.uploads
    reference = uploads.save("Photo.JPG", b"bytes")
    assert reference.startswith(PREFIX)
    file = uploads.revive(reference)
    assert file.get_client_original_name() == "Photo.JPG" and file.get_size() == 5 and file.extension() == "jpg" and file.get_content() == b"bytes" and file.path.is_file()
    assert uploads.revive("nothing") is None and uploads.revive(PREFIX + "../x.0") is None and uploads.revive(reference[:-3] + "bad") is None
    assert uploads.revive(PREFIX + "ghost.abc") is None
    (uploads.directory / (reference[len(PREFIX):].rsplit(".", 1)[0] + ".name")).unlink()
    assert uploads.revive(reference).get_client_original_name().endswith(".jpg")
    with pytest.raises(ValueError):
        TemporaryUploadedFile.from_state({"stored": "../x", "original": "x"})
    assert TemporaryUploadedFile.from_state(file.to_state()).get_size() == 5
    response = await client.post("/livewire/upload-file", files={"files[]": ("a.txt", b"hello", "text/plain")})
    response.assert_ok()
    sent = response.json()["paths"][0]
    assert (await client.post("/livewire/upload-file")).status_code == 422
    manager.app.make("config").set("livewire.upload_max_bytes", 3)
    assert (await client.post("/livewire/upload-file", files={"files[]": ("a.txt", b"hello", "text/plain")})).status_code == 413
    manager.app.make("config").set("livewire.upload_max_bytes", 1000)
    text, snapshot = await snap(manager, "gallery")
    result = await livewire.update(snapshot, updates={"avatar": sent})
    assert ">a.txt<" in result["effects"]["html"]
    assert (await livewire.update(snapshot, expect=422, updates={"avatar": PREFIX + "forged.abc"})).status_code == 422
    stored = await livewire.update(json.loads(result["snapshot"]), calls=[{"method": "save"}])
    assert stored["effects"]["html"]
    cleared = await livewire.update(json.loads(result["snapshot"]), updates={"avatar": None})
    assert ">none<" in cleared["effects"]["html"]
    file.delete()
    file.delete()


async def test_routes_assets_and_directives(app, manager, views, client):
    script = await client.get("/livewire/livewire.js")
    script.assert_ok()
    assert "javascript" in script.headers["content-type"] and "Livewire" in script.text and "max-age" in script.headers["cache-control"]
    views.write("lw_layout", "@livewireStyles|@livewireScripts|@livewireScriptConfig")
    out = app.make("view").render("lw_layout", {})
    assert "[wire\\:loading]" in out and '<script src="/livewire/livewire.js" data-uri="/livewire/update" data-upload="/livewire/upload-file" data-csrf="' in out and out.count("<script") == 2
    from kitsune.facades import Route
    from kitsune.http.response import JsonResponse

    Route.get("/not-html", lambda: JsonResponse({"a": 1})).middleware("web")
    assert (await client.get("/not-html")).json() == {"a": 1}


async def test_the_make_command(app, tmp_path):
    from kitsune.foundation import Application
    from kitsune.livewire import LivewireServiceProvider

    project = Application.configure(tmp_path / "proj").with_config({"session.driver": "array", "livewire.namespace": "app.livewire"}).create()
    project.register(LivewireServiceProvider)

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await project.make("console").run(list(argv), out), out.stream.getvalue()

    code, out = await run("make:livewire", "posts.create-post")
    component = tmp_path / "proj" / "app" / "livewire" / "posts" / "create_post.py"
    view = tmp_path / "proj" / "resources" / "views" / "livewire" / "posts" / "create-post.blade.html"
    assert code == 0 and component.is_file() and view.is_file() and "class CreatePost(Component)" in component.read_text() and "'livewire.posts.create-post'" in component.read_text()
    assert (tmp_path / "proj" / "app" / "livewire" / "__init__.py").is_file() and (tmp_path / "proj" / "app" / "livewire" / "posts" / "__init__.py").is_file()
    compile(component.read_text(), str(component), "exec")
    assert (await run("make:livewire", "posts.create-post"))[0] == 1
    assert (await run("make:livewire", "posts.create-post", "--force"))[0] == 0
    assert (await run("make:livewire", "bad name!"))[0] == 1


class Defaults(Component):
    untyped: int
    shape: "Nowhere"
    name = "kept"
    items: list = []


async def test_discovery_defaults_and_odd_state(app, manager, livewire, client):
    import datetime as dt

    hello = await manager.mount("hello", {"name": "Ada"})
    assert "Hello Ada" in hello and 'wire:name="hello"' in hello
    with pytest.raises(LivewireError, match="Unable to find"):
        manager.resolve("notcomp")
    with pytest.raises(ModuleNotFoundError, match="a_missing_dependency"):
        manager.resolve("broken")
    app.make("config").set("app.key", "plain-secret")
    assert len(manager.checksum({}, {})) == 64
    app.make("config").set("app.key", "base64:dGVzdA==")
    defaults = Defaults()
    assert defaults.untyped == 0 and defaults.name == "kept" and defaults.items == []
    defaults.reset("nothing-to-reset")
    assert Defaults.hints() is not None
    assert Defaults().render() == "livewire."
    assert Defaults().placeholder() == "<div></div>"

    class Async(Component):
        n: int = 0

        async def mount(self, n=0):
            self.n = n

        def render(self):
            return "<b>{{ n }}</b>"

    manager.component("async-mounted", Async)
    assert ">4</b>" in await manager.mount("async-mounted", {"n": 4})
    assert ">0</b>" in await manager.mount("async-mounted", {})
    manager.component("plain-params", Async.__bases__[0] and type("P", (Component,), {"__annotations__": {"n": int}, "render": lambda self: "<i>{{ n }}</i>"}))
    assert ">9</i>" in await manager.mount("plain-params", {"n": 9, "unknown": 1})
    from kitsune.livewire.manager import _PENDING

    _PENDING.set(None)
    assert manager.marker("hello", {}).startswith("<!--livewire:") and _PENDING.get()
    assert await hydrate({"__d": "2024-01-02", "k": "date"}) == dt.date(2024, 1, 2)
    text, snapshot = await snap(manager, "toolbox")
    result = await livewire.update(snapshot, updates={"tags": [{"a": {"b": 1}}]})
    result = await livewire.update(json.loads(result["snapshot"]), updates={"tags.0.a.b": 2})
    assert json.loads(result["snapshot"])["data"]["tags"] == [{"a": {"b": 2}}]
    project = Path(app.base_path()).parent
    assert project.exists()
