"""Livewire in a real browser: the JavaScript runtime against real components served by the real application."""
import asyncio

import pytest
import pytest_asyncio

from kitsune.dusk import BrowserManager, DuskServer
from kitsune.facades import Route
from kitsune.http.response import Response
from kitsune.livewire import Component, on
from test_blade import views  # noqa: F401

LOG = []


class Counter(Component):
    count: int = 0
    name: str = ""
    draft: str = ""
    open: bool = False
    ticks: int = 0
    picked: list = []

    def increment(self, by=1):
        self.count += by

    async def slow(self):
        await asyncio.sleep(0.4)
        self.count += 1

    def tick(self):
        self.ticks += 1

    def say(self):
        self.draft = f"said:{self.name}"

    def boom(self):
        raise RuntimeError("server exploded")

    def go(self):
        self.redirect("/lw-done")

    def run_js(self):
        self.js("document.title = 'ran ' + component.id.length")

    def announce(self):
        self.dispatch("announced", who="counter")

    def render(self):
        return """<div id="root">
  <span id="count">{{ count }}</span><button id="inc" wire:click="increment">+</button><button id="add" wire:click="increment(5)">+5</button>
  <button id="slow" wire:click="slow">slow</button><span id="loading" wire:loading>Loading…</span><span id="loading-other" wire:loading wire:target="tick">Other</span>
  <button id="loadclass" wire:click="slow" wire:loading.class="busy" wire:target="slow">class</button>
  <input id="live" wire:model.live="name"><p id="hello">Hello {{ name }}</p>
  <input id="deferred" wire:model="draft"><button id="say" wire:click="say">say</button><p id="draft">{{ draft }}</p>
  <input id="blur" wire:model.blur="name"><input id="lazy" wire:model.lazy="name"><input id="debounced" wire:model.live.debounce.50ms="name">
  <input type="checkbox" id="check" wire:model.live="open"> @if(open)<div id="panel">Open</div>@endif
  <button id="toggle" wire:click="$toggle('open')">toggle</button><button id="setter" wire:click="$set('count', 40)">set</button><button id="refresh" wire:click="$refresh">refresh</button>
  <button id="boom" wire:click="boom">boom</button><button id="go" wire:click="go">go</button><button id="js" wire:click="run_js">js</button><button id="announce" wire:click="announce">announce</button>
  <button id="js-dispatch" wire:click="$dispatch('from-button', {n: 3})">dispatch</button>
  <input id="enter" wire:keydown.enter="increment(10)"><form id="form" wire:submit="increment(2)"><button id="submit">submit</button></form>
  <a id="link" href="/never" wire:click.prevent="increment(7)">link</a><button id="confirm" wire:click="increment(100)" wire:confirm="Really?">confirm</button>
  <div id="poll" wire:poll.100ms="tick">{{ ticks }}</div>
  <select id="select" wire:model.live="name"><option value="">-</option><option value="b">B</option></select>
  <input type="checkbox" class="pick" value="a" wire:model.live="picked"><input type="checkbox" class="pick" value="b" wire:model.live="picked"><p id="picked">{{ ','.join(picked) }}</p>
  <div wire:ignore id="ignored">{{ count }}</div>
  <ul>@foreach([1, 2] as n)<li wire:key="n{{ n }}">{{ n }}-{{ count }}</li>@endforeach</ul>
</div>"""


class Listener(Component):
    heard: list = []
    n: int = 0

    @on("announced")
    def announced(self, who=None):
        self.heard = [*self.heard, who]

    @on("from-button")
    def from_button(self, n=0):
        self.n = n

    def render(self):
        return "<div id=\"listener\"><span id=\"heard\">{{ ','.join(heard) }}</span><span id=\"n\">{{ n }}</span></div>"


class Slow(Component):
    lazy = True
    message: str = ""

    def mount(self, message="arrived"):
        self.message = message

    def placeholder(self):
        return "<div id=\"placeholder\">please wait</div>"

    def render(self):
        return "<div id=\"lazy-result\">{{ message }}</div>"


class Child(Component):
    value: int = 0

    def bump(self):
        self.value += 1

    def render(self):
        return "<div class=\"child\"><b>{{ value }}</b><button class=\"bump\" wire:click=\"bump\">bump</button></div>"


class Parent(Component):
    title: str = "one"

    def rename(self):
        self.title = "two"

    def render(self):
        return "<div id=\"parent\"><h1 id=\"title\">{{ title }}</h1><button id=\"rename\" wire:click=\"rename\">rename</button><livewire:child /></div>"


class Upload(Component):
    photo: object = None
    shown: str = ""

    def save(self):
        self.shown = f"{self.photo.get_client_original_name()}:{self.photo.get_size()}"

    def render(self):
        return "<div><input type=\"file\" id=\"photo\" wire:model=\"photo\"><button id=\"upload\" wire:click=\"save\">save</button><p id=\"shown\">{{ shown }}</p></div>"


class Form(Component):
    email: str = ""
    rules = {"email": "required|email"}

    def save(self):
        self.validate_sync = True

    async def submit(self):
        await self.validate()
        self.dispatch("announced", who=self.email)

    def render(self):
        return "<form id=\"signup\" wire:submit=\"submit\"><input id=\"email\" wire:model=\"email\">@error('email')<em id=\"error\">{{ message }}</em>@enderror<button id=\"send\">send</button></form>"


@pytest_asyncio.fixture
async def page(app, client, views, tmp_path):
    manager = app.make("livewire")
    for name, cls in (("counter", Counter), ("listener", Listener), ("slow", Slow), ("child", Child), ("parent", Parent), ("upload", Upload), ("form", Form)):
        manager.component(name, cls)
    views.write("shell", "<!doctype html><html><head><title>Livewire</title>@livewireStyles</head><body>@yield('body')@livewireScripts</body></html>")
    views.write("counter_page", "@extends('shell')@section('body')<livewire:counter /><livewire:listener />@endsection")
    views.write("lazy_page", "@extends('shell')@section('body')<livewire:slow message=\"loaded!\" />@endsection")
    views.write("parent_page", "@extends('shell')@section('body')<livewire:parent />@endsection")
    views.write("upload_page", "@extends('shell')@section('body')<livewire:upload />@endsection")
    views.write("form_page", "@extends('shell')@section('body')<livewire:form /><livewire:listener />@endsection")
    from kitsune.view import view

    for path, name in (("/lw-counter", "counter_page"), ("/lw-lazy", "lazy_page"), ("/lw-parent", "parent_page"), ("/lw-upload", "upload_page"), ("/lw-form", "form_page")):
        Route.get(path, (lambda n: lambda: view(n))(name)).middleware("web")
    Route.get("/lw-done", lambda: Response("<html><title>done</title><body>done</body></html>", 200, {"content-type": "text/html"})).middleware("web")
    server = await DuskServer(app).start()
    browsers = await BrowserManager(app, server.url, wait=4).start()
    browser = await browsers.new_browser()
    try:
        yield browser
    finally:
        await browsers.stop()
        await server.stop()


async def test_actions_arguments_and_magic_actions(page):
    b = page
    await b.visit("/lw-counter")
    await b.click("#inc")
    await b.wait_for_text_in("#count", "1")
    await b.click("#add")
    await b.wait_for_text_in("#count", "6")
    await b.click("#setter")
    await b.wait_for_text_in("#count", "40")
    await b.click("#toggle")
    await b.wait_for("#panel")
    await b.click("#toggle")
    await b.wait_until_missing("#panel")
    await b.click("#refresh")
    await b.click("#link")
    await b.wait_for_text_in("#count", "47")
    await b.assert_path_is("/lw-counter")                                                                 # .prevent kept the link from navigating
    await b.assert_see_in("ul li:first-child", "1-47")
    await b.assert_see_in("#ignored", "0")                                                                # wire:ignore: not touched by the morph


async def test_models_modifiers_and_keyboard(page):
    b = page
    await b.visit("/lw-counter")
    await b.type("#live", "Ada")
    await b.wait_for_text_in("#hello", "Hello Ada")
    await b.type("#deferred", "later")
    await b.pause(300)
    await b.assert_see_in("#draft", "")                                                                   # deferred: nothing sent yet
    await b.click("#say")
    await b.wait_for_text_in("#draft", "said:Ada")                                                        # the deferred value travels with the next action
    await b.assert_input_value("deferred", "said:Ada")                                                     # and the server changed it, so the browser shows the server's value
    await b.type("#blur", "Grace")
    await b.pause(300)
    await b.assert_see_in("#hello", "Ada")
    await b.focus("#deferred")
    await b.wait_for_text_in("#hello", "Hello Grace")
    await b.type("#lazy", "Hopper")
    await b.press("#say")
    await b.wait_for_text_in("#hello", "Hello Hopper")
    await b.type("#debounced", "Lovelace")
    await b.wait_for_text_in("#hello", "Hello Lovelace")
    await b.select("#select", "b")
    await b.wait_for_text_in("#hello", "Hello b")
    await b.check("#check")
    await b.wait_for("#panel")
    await b.uncheck("#check")
    await b.wait_until_missing("#panel")
    await b.click(".pick[value=a]")
    await b.click(".pick[value=b]")
    await b.wait_for_text_in("#picked", "a,b")
    await b.click(".pick[value=a]")
    await b.wait_for_text_in("#picked", "b")
    await b.keys("#enter", "{enter}")
    await b.wait_for_text_in("#count", "10")
    await b.click("#submit")
    await b.wait_for_text_in("#count", "12")
    await b.accept_dialogs().click("#confirm")
    await b.wait_for_text_in("#count", "112")
    await b.dismiss_dialogs().click("#confirm")
    await b.pause(300)
    await b.assert_see_in("#count", "112")


async def test_loading_polling_errors_redirects_and_scripts(page):
    b = page
    await b.visit("/lw-counter")
    await b.click("#slow")
    await b.wait_for("#loading")
    await b.assert_missing("#loading-other")
    await b.wait_until_missing("#loading")
    await b.click("#loadclass")
    await b.wait_for("#loadclass.busy")
    await b.wait_until("!document.querySelector('#loadclass').classList.contains('busy')")
    await b.wait_until("Number(document.getElementById('poll').textContent) >= 2", 5)
    await b.script("window.__errors = []; document.addEventListener('livewire:error', e => window.__errors.push(e.detail.error.message))")
    await b.click("#boom")
    await b.wait_until("window.__errors.length === 1")
    await b.click("#js")
    await b.wait_until("document.title.startsWith('ran ')")
    await b.click("#go")
    await b.wait_for_location("/lw-done")
    await b.assert_title("done")


async def test_events_between_components_and_the_javascript_api(page):
    b = page
    await b.visit("/lw-counter")
    await b.click("#announce")
    await b.wait_for_text_in("#heard", "counter")
    await b.click("#js-dispatch")
    await b.wait_for_text_in("#n", "3")
    await b.script("window.seen = []; Livewire.on('browser-event', d => window.seen.push(d.x)); Livewire.dispatch('browser-event', {x: 5})")
    await b.assert_script("window.seen[0]", 5)
    assert await b.script("Livewire.all().length") == 2
    await b.assert_script("Livewire.find(Livewire.all()[0].id) === Livewire.all()[0]")
    await b.script("Livewire.dispatch('announced', {who: 'api'})")
    await b.wait_for_text_in("#heard", "counter,api")
    await b.script("Livewire.dispatch('announced', {who: 'targeted'}, 'nobody')")
    await b.pause(200)
    await b.assert_see_in("#heard", "counter,api")


async def test_validation_in_the_browser(page):
    b = page
    await b.visit("/lw-form")
    await b.type("#email", "nope")
    await b.click("#send")
    await b.wait_for("#error")
    await b.assert_see_in("#error", "email")
    await b.type("#email", "ada@example.com")
    await b.click("#send")
    await b.wait_until_missing("#error")
    await b.wait_for_text_in("#heard", "ada@example.com")


async def test_lazy_children_and_uploads(page, tmp_path):
    b = page
    await b.visit("/lw-lazy")
    await b.wait_for("#lazy-result")
    await b.assert_see_in("#lazy-result", "loaded!")
    await b.assert_missing("#placeholder")
    await b.visit("/lw-parent")
    await b.click(".bump")
    await b.click(".bump")
    await b.wait_for_text_in(".child b", "2")
    await b.click("#rename")
    await b.wait_for_text_in("#title", "two")
    await b.assert_see_in(".child b", "2")                                                                # the child kept its own state through the parent's re-render
    await b.click(".bump")
    await b.wait_for_text_in(".child b", "3")
    sample = tmp_path / "photo.txt"
    sample.write_text("12345")
    await b.visit("/lw-upload")
    events = []
    await b.script("window.__up = []; ['start', 'finish', 'error'].forEach(n => document.addEventListener('livewire-upload-' + n, () => window.__up.push(n)))")
    await b.attach("photo", sample)
    await b.wait_until("window.__up.includes('finish')")
    await b.click("#upload")
    await b.wait_for_text_in("#shown", "photo.txt:5")
    assert events == []
