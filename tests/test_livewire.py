"""Livewire, server side: mounting with signed snapshots, updates, actions, validation, events, children, lazy loading, pagination and uploads."""
import json
import re
from html import unescape

import pytest

from kitsune.facades import Route
from kitsune.http.response import HTMLResponse
from kitsune.livewire import Component, WithPagination, computed, on
from kitsune.livewire.manager import LivewireError
from kitsune.livewire.state import StateError, coerce, dehydrate, hydrate
from kitsune.validation.exceptions import ValidationException
from app.models.post import Post
from test_blade import views  # noqa: F401


class Counter(Component):
    count: int = 0
    label: str = "Count"
    locked = ["label"]

    def mount(self, start=0, label=None):
        self.count = int(start)
        if label:
            self.label = label

    def increment(self, by=1):
        self.count += int(by)

    async def slow_reset(self):
        self.reset("count")

    def render(self):
        return "<div>{{ label }}: <span>{{ count }}</span> {{ doubled }}</div>"

    @computed
    def doubled(self):
        return self.count * 2


class Signup(Component):
    name: str = ""
    email: str = ""
    rules = {"name": "required|min:3", "email": "required|email"}

    async def save(self):
        data = await self.validate()
        self.dispatch("saved", name=data["name"])
        self.reset("name", "email")

    async def check_name(self):
        await self.validate_only("name")

    def go(self):
        self.redirect("/elsewhere")

    def script(self):
        self.js("window.__ran = true")

    def render(self):
        return "<form>@error('name')<b>{{ message }}</b>@enderror@error('email')<i>{{ message }}</i>@enderror<p>{{ name }}</p></form>"


class Listener(Component):
    seen: list = []

    @on("saved")
    def heard(self, name=None):
        self.seen.append(name)

    listeners = {"ping": "heard"}

    def hydrate(self):
        self.hydrated = True

    def updating(self, name, value):
        self.log = ("updating", name)

    def render(self):
        return "<div>{{ seen }}</div>"


class Parent(Component):
    title: str = "p"

    def render(self):
        return "<section>{{ title }}<livewire:counter :start=\"7\" /><livewire:counter wire:key=\"second\" :start=\"1\" /></section>"


class Lazy(Component):
    lazy = True
    value: str = ""

    def mount(self, value="loaded"):
        self.value = value

    def placeholder(self):
        return "<p>loading…</p>"

    def render(self):
        return "<p>{{ value }}</p>"


class Pages(WithPagination, Component):
    def render(self):
        return "<div>page {{ page }}</div>"


HOOKS = []


class Hooked(Component):
    name: str = ""
    items: list = []
    flags: dict = {}
    def updating_name(self, value):
        HOOKS.append(("updating_name", value))

    def updated_name(self, value):
        HOOKS.append(("updated_name", value))

    def updated(self, path, value):
        HOOKS.append(("updated", path))

    def render(self):
        return "<div>{{ name }}{{ items }}{{ flags }}</div>"


@pytest.fixture
def livewire(app, views, client):
    manager = app.make("livewire")
    manager.components.clear()
    for name, cls in (("counter", Counter), ("signup", Signup), ("listener", Listener), ("parent", Parent), ("lazy", Lazy), ("pages", Pages), ("hooked", Hooked)):
        manager.component(name, cls)
    Listener.seen = []
    HOOKS.clear()

    class Helper:
        def page(self, source: str):
            views.write("lw_page", source)
            Route.get("/lw", lambda: __import__("kitsune.view", fromlist=["view"]).view("lw_page")).middleware("web")
            return client

        @staticmethod
        def snapshot(text: str, index: int = 0):
            found = re.findall(r'wire:snapshot="([^"]*)"', text)
            return json.loads(unescape(found[index]))

        async def update(self, snapshot, updates=None, calls=None, expect=200):
            response = await client.post_json("/livewire/update", {"components": [{"snapshot": json.dumps(snapshot), "updates": updates or {}, "calls": calls or []}]})
            response.assert_status(expect)
            return response.json()["components"][0] if expect == 200 else response

    return Helper()


async def test_a_page_mounts_a_component_with_a_signed_snapshot(livewire, client, app):
    client_ = livewire.page("<main><livewire:counter :start=\"5\" label=\"Total\" />@livewire('counter', {'start': 2})</main>")
    text = (await client_.get("/lw")).text
    assert text.count("wire:id=") == 2 and "Total: <span>5</span> 10" in text and "Count: <span>2</span> 4" in text and "<!--livewire:" not in text
    snapshot = livewire.snapshot(text)
    assert snapshot["data"] == {"count": 5, "label": "Total"} and snapshot["memo"]["name"] == "counter" and len(snapshot["checksum"]) == 64
    assert app.make("livewire").checksum(snapshot["data"], snapshot["memo"]) == snapshot["checksum"]


async def test_actions_updates_and_computed_properties(livewire, client):
    text = (await livewire.page("<livewire:counter :start=\"1\" />").get("/lw")).text
    first = livewire.snapshot(text)
    result = await livewire.update(first, calls=[{"method": "increment", "params": [4]}])
    assert "<span>5</span> 10" in result["effects"]["html"]
    second = json.loads(result["snapshot"])
    assert second["data"]["count"] == 5
    result = await livewire.update(second, updates={"count": "9"})                                       # text from the browser is coerced to the declared int
    assert json.loads(result["snapshot"])["data"]["count"] == 9
    result = await livewire.update(second, calls=[{"method": "slow_reset", "params": []}, {"method": "$refresh"}])
    assert json.loads(result["snapshot"])["data"]["count"] == 0
    result = await livewire.update(second, calls=[{"method": "$set", "params": ["count", 3]}, {"method": "$toggle", "params": ["count"]}])
    assert json.loads(result["snapshot"])["data"]["count"] is False or json.loads(result["snapshot"])["data"]["count"] == 0


async def test_tampering_unknown_actions_and_locked_properties_are_refused(livewire, client):
    snapshot = livewire.snapshot((await livewire.page("<livewire:counter />").get("/lw")).text)
    forged = {**snapshot, "data": {**snapshot["data"], "count": 999}}
    assert (await livewire.update(forged, expect=419)).status_code == 419
    for kwargs in (dict(updates={"label": "hacked"}), dict(updates={"nonexistent": 1}), dict(calls=[{"method": "render"}]), dict(calls=[{"method": "_private"}]),
                   dict(calls=[{"method": "mount", "params": []}]), dict(calls=[{"method": "dispatch", "params": ["x"]}])):
        assert (await livewire.update(snapshot, expect=422, **kwargs)).status_code == 422, kwargs
    for body in ({"components": [{}]}, ["not", "an", "object"]):
        assert (await client.post_json("/livewire/update", body)).status_code in (422, 500)
    bad = {"data": {}, "memo": {"id": "x", "name": "../../os", "children": {}}, "checksum": ""}
    bad["checksum"] = client.app.make("livewire").checksum(bad["data"], bad["memo"])
    assert (await livewire.update(bad, expect=422)).status_code == 422                                   # even a correctly signed snapshot cannot name an arbitrary class
    bad["memo"]["name"] = "nothing-here"
    bad["checksum"] = client.app.make("livewire").checksum(bad["data"], bad["memo"])
    assert (await livewire.update(bad, expect=422)).status_code == 422


async def test_validation_events_redirects_and_scripts(livewire, client):
    snapshot = livewire.snapshot((await livewire.page("<livewire:signup />").get("/lw")).text)
    result = await livewire.update(snapshot, updates={"name": "ab", "email": "nope"}, calls=[{"method": "save"}])
    assert "<b>" in result["effects"]["html"] and "<i>" in result["effects"]["html"] and "dispatches" not in result["effects"]
    state = json.loads(result["snapshot"])
    assert state["memo"]["errors"]["name"] and state["data"]["name"] == "ab"
    result = await livewire.update(state, updates={"name": "Ada", "email": "ada@example.com"}, calls=[{"method": "save"}])
    assert result["effects"]["dispatches"] == [{"name": "saved", "params": {"name": "Ada"}}] and "<b>" not in result["effects"]["html"] and json.loads(result["snapshot"])["data"]["name"] == ""
    result = await livewire.update(state, updates={"name": "ab"}, calls=[{"method": "check_name"}])
    assert "<b>" in result["effects"]["html"] and "<i>" in result["effects"]["html"]                     # the email error from before is kept; only `name` was re-validated
    result = await livewire.update(snapshot, calls=[{"method": "go"}])
    assert result["effects"]["redirect"] == "/elsewhere" and result["effects"]["html"] is None
    result = await livewire.update(snapshot, calls=[{"method": "script"}])
    assert result["effects"]["xjs"] == ["window.__ran = true"]


async def test_lifecycle_hooks_and_nested_updates(livewire, client):
    snapshot = livewire.snapshot((await livewire.page("<livewire:hooked />").get("/lw")).text)
    result = await livewire.update(snapshot, updates={"name": "x", "items": ["a", "b"], "flags.k": 1})
    assert HOOKS[:3] == [("updating_name", "x"), ("updated", "name"), ("updated_name", "x")] and ("updated", "flags.k") in HOOKS[3:]
    state = json.loads(result["snapshot"])
    assert (await livewire.update(snapshot, expect=422, updates={"items.5": "x"})).status_code == 422
    result = await livewire.update(state, updates={"items.1": "z", "flags.k": 2})
    assert json.loads(result["snapshot"])["data"]["items"] == ["a", "z"] and json.loads(result["snapshot"])["data"]["flags"] == {"k": 2}
    listener = livewire.snapshot((await livewire.page("<livewire:listener />").get("/lw")).text)
    assert listener["memo"]["listeners"] == {"saved": "heard", "ping": "heard"}
    result = await livewire.update(listener, calls=[{"method": "heard", "params": ["Ada"]}])
    assert "Ada" in result["effects"]["html"]


async def test_children_are_stubbed_after_the_first_render_and_lazy_components_load_later(livewire, client):
    text = (await livewire.page("<livewire:parent />").get("/lw")).text
    parent = livewire.snapshot(text, 0)
    assert text.count("wire:id=") == 3 and sorted(parent["memo"]["children"]) == ["counter:0", "second"]
    result = await livewire.update(parent, updates={"title": "q"})
    assert result["effects"]["html"].count("wire:stub") == 2 and "q" in result["effects"]["html"] and "wire:snapshot" in result["effects"]["html"].split("<div")[0] + result["effects"]["html"]
    assert json.loads(result["snapshot"])["memo"]["children"] == parent["memo"]["children"]
    lazy_text = (await livewire.page("<livewire:lazy value=\"hello\" />").get("/lw")).text
    assert "loading…" in lazy_text and "wire:lazy" in lazy_text
    lazy = livewire.snapshot(lazy_text)
    assert lazy["memo"]["lazy"] is True and lazy["memo"]["params"] == {"value": "hello"}
    result = await livewire.update(lazy, calls=[{"method": "__lazy"}])
    assert ">hello</p>" in result["effects"]["html"] and json.loads(result["snapshot"])["memo"]["lazy"] is False


async def test_pagination_state(livewire, client):
    for i in range(25):
        await Post.create({"title": f"p{i}"})
    snapshot = livewire.snapshot((await livewire.page("<livewire:pages />").get("/lw")).text)
    for call, expected in (("next_page", 2), ("previous_page", 1), ("reset_page", 1)):
        result = await livewire.update(snapshot, calls=[{"method": call}])
        assert json.loads(result["snapshot"])["data"]["page"] == expected
    result = await livewire.update(snapshot, calls=[{"method": "go_to_page", "params": ["3"]}])
    assert json.loads(result["snapshot"])["data"]["page"] == 3
    paginator = await Pages().paginate(Post.query.order_by("id"), 10)
    assert len(paginator.items) == 10 and paginator.total == 25
    component = Pages()
    component.page = 99
    assert (await component.paginate(Post.query, 10)).current_page == 3


def test_state_conversion():
    import datetime as dt

    class Weird:
        pass

    with pytest.raises(StateError, match="cannot be stored"):
        dehydrate({"a": Weird()}, "p")
    assert dehydrate({"d": dt.date(2024, 1, 2), "t": dt.datetime(2024, 1, 2, 3, 4), "n": None, "l": (1, 2)}) == {"d": {"__d": "2024-01-02", "k": "date"}, "t": {"__d": "2024-01-02T03:04:00", "k": "datetime"}, "n": None, "l": [1, 2]}
    assert coerce("5", int) == 5 and coerce("", int) == 0 and coerce("1.5", float) == 1.5 and coerce("true", bool) is True and coerce("off", bool) is False and coerce(3, str) == "3"
    assert coerce("", int | None) is None and coerce("x", None) == "x" and coerce(None, int) is None and coerce("", float | None) is None and coerce(True, bool) is True
    with pytest.raises(StateError):
        coerce("abc", int)


def test_a_livewire_tag_must_close_itself(views):
    from kitsune.view.blade.errors import BladeSyntaxError

    with pytest.raises(BladeSyntaxError, match="must be self-closing"):
        views.run("<livewire:counter>")
