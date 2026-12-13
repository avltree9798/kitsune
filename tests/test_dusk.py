"""Dusk, with a real Chromium: the browser API against pages the tests serve from the real application on a real port."""
import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio

from kitsune.dusk import BrowserManager, Component, DuskServer, Page
from kitsune.dusk.browser import key_name
from kitsune.facades import Route
from kitsune.http.response import HTMLResponse
from app.models.user import User

FORM = """<!doctype html><html><head><title>Dusk Form</title></head><body>
<h1 id="heading" dusk="heading">Form page</h1>
<a href="/dusk/other?x=1&y=2#frag">Go elsewhere</a> <a href="/dusk/form">Self</a>
<form id="f" action="/dusk/result" method="get">
  <input id="name" name="name" value="initial">
  <input name="email" type="email">
  <textarea name="bio"></textarea>
  <select name="colour" id="colour"><option value="red">Red</option><option value="green">Green</option><option value="blue" disabled>Blue</option></select>
  <input type="checkbox" name="terms" value="yes"> <input type="checkbox" name="extras" value="a"> <input type="checkbox" name="extras" value="b">
  <input type="radio" name="plan" value="free"> <input type="radio" name="plan" value="pro">
  <input type="file" name="avatar" id="avatar">
  <input id="locked" name="locked" disabled value="x">
  <button type="submit" name="go" id="save">Save</button>
  <input type="submit" value="Send it">
  <button type="button" id="off" disabled>Unavailable</button>
</form>
<div id="out" dusk="out"></div><div id="empty"></div><div id="hidden" style="display:none">Secret</div>
<button type="button" id="reveal" onclick="setTimeout(() => { document.getElementById('late').textContent = 'Arrived'; document.getElementById('late').style.display = 'block'; }, 150)">Reveal</button>
<div id="late" style="display:none"></div>
<button type="button" id="gone" onclick="setTimeout(() => document.getElementById('vanish').remove(), 150)">Vanish</button><div id="vanish">Going soon</div>
<button type="button" id="alerter" onclick="alert('Heads up')">Alert</button>
<button type="button" id="confirmer" onclick="document.getElementById('out').textContent = confirm('Sure?') ? 'yes' : 'no'">Confirm</button>
<button type="button" id="prompter" onclick="document.getElementById('out').textContent = prompt('Name?') || 'none'">Prompt</button>
<button type="button" id="dbl" ondblclick="document.getElementById('out').textContent = 'double'" oncontextmenu="document.getElementById('out').textContent = 'context'; return false;">Click me</button>
<div id="hover" onmouseover="document.getElementById('out').textContent = 'hovered'" style="padding:10px">Hover me</div>
<div id="src" draggable="false" style="width:40px;height:40px;background:#ccc" onmousedown="window.dragged = 'down'">Src</div><div id="dst" style="width:40px;height:40px;background:#aaa" onmouseup="window.dropped = window.dragged === 'down'">Dst</div>
<input id="keys" onkeydown="if (event.key === 'Enter') document.getElementById('out').textContent = 'enter:' + this.value">
<div style="height:3000px"></div><div id="bottom" data-kind="footer" aria-label="Bottom of page" class="one two">Bottom</div>
<script>console.log('page loaded'); console.error('page problem'); document.cookie = 'plain=cookie; path=/';</script></body></html>"""


async def result(request):
    return HTMLResponse(f"<html><head><title>Result</title></head><body><p id='q'>{json.dumps(dict(request.query_params.multi_items()))}</p></body></html>")


async def other():
    return HTMLResponse("<html><head><title>Other</title></head><body><h1>Other page</h1></body></html>")


async def whoami(request):
    user = await request.user()
    return HTMLResponse(f"<html><body><p id='who'>{user.name if user else 'nobody'}</p></body></html>")


class FormPage(Page):
    def url(self):
        return "/dusk/form"

    def assert_(self, browser):
        return browser.assert_title("Dusk Form")

    def elements(self):
        return {"@heading": "#heading", "@submit": "#save"}


class Panel(Component):
    def selector(self):
        return "#f"

    def assert_(self, browser):
        return browser.assert_visible("#name")

    def elements(self):
        return {"@name": "#name"}


@pytest_asyncio.fixture
async def dusk(app, client, tmp_path):
    Route.get("/dusk/form", lambda: HTMLResponse(FORM)).middleware("web").name("dusk.form")
    Route.get("/dusk/result", result).middleware("web")
    Route.get("/dusk/other", other).middleware("web")
    Route.get("/dusk/whoami", whoami).middleware("web")
    server = await DuskServer(app).start()
    manager = await BrowserManager(app, server.url, screenshots=tmp_path / "shots", console=tmp_path / "console", wait=3).start()
    browser = await manager.new_browser()
    browser.manager, browser.server = manager, server
    try:
        yield browser
    finally:
        await manager.stop()
        await server.stop()


async def test_visiting_pages_and_asserting_their_address(dusk):
    b = dusk
    await b.visit("/dusk/form")
    await (await b.assert_title("Dusk Form")).assert_title_contains("Form")
    await b.assert_path_is("/dusk/form")
    await b.assert_path_is_not("/other")
    await b.assert_path_begins_with("/dusk")
    await b.assert_path_ends_with("form")
    await b.assert_path_contains("usk/fo")
    await b.assert_scheme_is("http")
    await b.assert_host_is("127.0.0.1")
    await b.assert_port_is(b.base_url.rsplit(":", 1)[1])
    await b.click_link("Go elsewhere")
    await b.wait_for_location("/dusk/other")
    await b.assert_query_string_has("x")
    await b.assert_query_string_has("y", "2")
    await b.assert_query_string_missing("z")
    await b.assert_fragment_is("frag")
    await b.assert_url_is(f"{b.base_url}/dusk/other?x=1&y=2#frag")
    await b.back()
    await b.assert_path_is("/dusk/form")
    await b.forward()
    await b.assert_path_is("/dusk/other")
    await b.refresh()
    await b.assert_see("Other page")
    await b.visit_route("dusk.form")
    await b.assert_route_is("dusk.form")
    await b.wait_for_route("dusk.form")
    assert await b.url() == f"{b.base_url}/dusk/form" and await b.title() == "Dusk Form"
    await b.visit(f"{b.base_url}/dusk/other")                                                         # absolute URLs are used as they are
    await b.assert_url_is("/dusk/other")
    for failing in (b.assert_title("Nope"), b.assert_title_contains("Nope"), b.assert_url_is("/nope"), b.assert_scheme_is("https"), b.assert_host_is("example.test"), b.assert_port_is(1),
                    b.assert_path_is("/nope"), b.assert_path_is_not("/dusk/other"), b.assert_path_begins_with("/x"), b.assert_path_ends_with("x"), b.assert_path_contains("zzz"),
                    b.assert_fragment_is("nope"), b.assert_query_string_has("nope")):
        with pytest.raises(AssertionError):
            await failing
    await b.visit("/dusk/other?x=1")
    for failing in (b.assert_query_string_has("x", "9"), b.assert_query_string_missing("x")):
        with pytest.raises(AssertionError):
            await failing


async def test_page_objects_and_components(dusk):
    b = dusk
    await b.visit(FormPage())
    await b.assert_see_in("@heading", "Form page")
    await b.click("@submit")
    await b.assert_path_is("/dusk/result")
    await b.visit("/dusk/other")
    with pytest.raises(AssertionError):
        await b.on(FormPage())                                                                         # the page's own check fails: this is not that page
    await b.visit("/dusk/form")
    await b.on(FormPage())
    await b.within(Panel(), lambda panel: panel.type("@name", "scoped"))
    await b.assert_input_value("name", "scoped")
    assert not b.prefixes and not b.components
    with pytest.raises(NotImplementedError):
        Page().url()
    assert Page().assert_(b) is None and Page().elements() == {} and Component().assert_(b) is None and Component().elements() == {}
    with pytest.raises(NotImplementedError):
        Component().selector()
    with pytest.raises(AttributeError):
        Page().missing


async def test_forms(dusk):
    b = dusk
    await b.visit("/dusk/form")
    await b.type("name", "Ada")
    await b.type("email", "ada@example.com")
    await b.type("bio", "first line")
    await b.append("bio", " and more")
    await b.assert_input_value("bio", "first line and more")
    await b.clear("bio")
    await b.assert_input_value("bio", "")
    await b.type_slowly("bio", "slow", pause=1)
    await b.assert_value("bio", "slow")
    await b.assert_value_is_not("bio", "fast")
    await b.assert_input_value_is_not("bio", "fast")
    assert await b.value("name") == "Ada"
    await b.value("name", "Grace")
    assert await b.value("#name") == "Grace"
    await b.select("colour", "green")
    await b.assert_selected("colour", "green")
    await b.assert_not_selected("colour", "red")
    await b.select("colour")                                                                           # no value: the first enabled option
    await b.assert_selected("colour", "red")
    await b.assert_select_has_options("colour", ["red", "green"])
    await b.assert_select_has_option("colour", "blue")
    await b.assert_select_missing_options("colour", ["purple"])
    await b.assert_select_missing_option("colour", "purple")
    await b.check("terms")
    await b.assert_checked("terms")
    await b.uncheck("terms")
    await b.assert_not_checked("terms")
    await b.check("extras", "b")
    await b.assert_checked("extras", "b")
    await b.assert_not_checked("extras", "a")
    await b.uncheck("extras", "b")
    await b.radio("plan", "pro")
    await b.assert_radio_selected("plan", "pro")
    await b.assert_radio_not_selected("plan", "free")
    await b.check("terms")
    await b.press("Save")
    await b.wait_for_location("/dusk/result")
    submitted = json.loads(await b.text("#q"))
    assert submitted["name"] == "Grace" and submitted["email"] == "ada@example.com" and submitted["colour"] == "red" and submitted["terms"] == "yes" and submitted["plan"] == "pro"
    for how in ("Send it", "save", "go", "form #save"):                                                  # a button by text or value, id, name or CSS
        await b.visit("/dusk/form")
        await b.press(how)
        await b.wait_for_location("/dusk/result")
    await b.visit("/dusk/form")
    await b.check("terms")
    await b.radio("plan", "pro")
    await b.select("colour", "green")
    await b.type("name", "Ada")
    for failing in (b.type("nonexistent-field", "x"), b.assert_input_value("name", "not it"), b.assert_input_value_is_not("name", "Ada"), b.assert_selected("colour", "nothing"),
                    b.assert_not_selected("colour", "green"), b.assert_not_checked("terms"), b.assert_select_has_options("colour", ["purple"]), b.assert_select_missing_options("colour", ["red"]),
                    b.assert_radio_selected("plan", "free"), b.assert_radio_not_selected("plan", "pro")):
        with pytest.raises(AssertionError):
            await failing
    await b.uncheck("terms")
    with pytest.raises(AssertionError):
        await b.assert_checked("terms")
    path = Path(__file__)
    await b.attach("avatar", path)
    assert await b.script("document.getElementById('avatar').files[0].name") == path.name


async def test_elements_and_text(dusk):
    b = dusk
    await b.visit("/dusk/form")
    await b.assert_see("Form page")
    await b.assert_see("form PAGE")                                                                     # case-insensitive, like the visible text
    await b.assert_dont_see("Secret")
    await b.assert_see_in("#heading", "Form")
    await b.assert_dont_see_in("#heading", "Nope")
    await b.assert_see_nothing_in("#empty")
    await b.assert_see_anything_in("#heading")
    await b.assert_see_link("Go elsewhere")
    await b.assert_dont_see_link("Nowhere")
    await b.assert_present("#hidden")
    await b.assert_not_present("#nope")
    await b.assert_visible("#heading")
    await b.assert_missing("#hidden")
    await b.assert_missing("#nope")
    await b.assert_element_count("input[type=checkbox]", 3)
    assert await b.elements("input[type=radio]") == 2 and await b.text("@heading") == "Form page"
    await b.assert_enabled("name")
    await b.assert_disabled("locked")
    await b.assert_button_enabled("Save")
    await b.assert_button_disabled("Unavailable")
    await b.assert_attribute("#bottom", "data-kind", "footer")
    await b.assert_attribute_contains("#bottom", "class", "two")
    await b.assert_attribute_doesnt_contain("#bottom", "class", "three")
    await b.assert_aria_attribute("#bottom", "label", "Bottom of page")
    await b.assert_data_attribute("#bottom", "kind", "footer")
    assert await b.attribute("#bottom", "data-kind") == "footer"
    with pytest.raises(AssertionError):
        await b.assert_in_viewport("#bottom")                                                           # 3000px below the fold
    await b.scroll_to("#bottom")
    await b.assert_in_viewport("#bottom")
    await b.focus("#name")
    await b.assert_focused("name")
    await b.assert_not_focused("email")
    await b.assert_source_has("Form page")
    await b.assert_source_missing("never in the source")
    assert "<h1" in await b.source()
    await b.assert_script("1 + 1", 2)
    await b.assert_script("true")
    assert await b.script("(n) => n * 2", 21) == 42
    for failing in (b.assert_see("Not here"), b.assert_dont_see("Form page"), b.assert_see_in("#heading", "Nope"), b.assert_dont_see_in("#heading", "Form"), b.assert_see_anything_in("#empty"),
                    b.assert_see_nothing_in("#heading"), b.assert_see_link("Nowhere"), b.assert_dont_see_link("Self"), b.assert_present("#nope"), b.assert_not_present("#heading"),
                    b.assert_visible("#hidden"), b.assert_missing("#heading"), b.assert_element_count("input", 1), b.assert_enabled("locked"), b.assert_disabled("name"),
                    b.assert_button_enabled("Unavailable"), b.assert_button_disabled("Save"), b.assert_attribute("#bottom", "data-kind", "nope"),
                    b.assert_attribute_contains("#bottom", "class", "nope"), b.assert_attribute_doesnt_contain("#bottom", "class", "one"),
                    b.assert_focused("email"), b.assert_not_focused("name"), b.assert_source_has("zzz"), b.assert_source_missing("Form page"), b.assert_script("1 + 1", 3)):
        with pytest.raises(AssertionError):
            await failing


async def test_scoping_with_within(dusk):
    b = dusk
    await b.visit("/dusk/form")
    seen = []

    async def inside(scoped):
        seen.append(list(scoped.prefixes))
        await scoped.type("email", "scoped@example.com")
        await scoped.assert_dont_see("Form page")
        await scoped.click()
        await scoped.double_click()

    await b.within("#f", inside)
    assert seen == [["#f"]]
    await b.assert_input_value("email", "scoped@example.com")
    await b.with_("#f", lambda scoped: scoped.press("Save"))
    await b.assert_path_is("/dusk/result")
    await b.visit("/dusk/form")
    await b.within("body", lambda scoped: scoped.within("#f", lambda deeper: seen.append(list(deeper.prefixes))))
    assert seen[-1] == ["body", "#f"] and not b.prefixes
    await b.within("body", lambda scoped: scoped.assert_see_link("Go elsewhere"))
    await b.within("body", lambda scoped: scoped.click_link("Self"))
    await b.within("#f", lambda scoped: scoped.assert_dont_see_link("Go elsewhere"))
    await b.within("body", lambda scoped: scoped.wait_for_text("Form page"))
    await b.when_available("#heading", lambda scoped: scoped.assert_see("Form page"))


async def test_mouse_keyboard_and_javascript_dialogs(dusk):
    b = dusk
    await b.visit("/dusk/form")
    await b.double_click("#dbl")
    await b.assert_see_in("#out", "double")
    await b.right_click("#dbl")
    await b.assert_see_in("#out", "context")
    await b.hover("#hover")
    await b.assert_see_in("#out", "hovered")
    await b.mouseover("#hover")
    await b.drag("#src", "#dst")
    await b.assert_script("window.dropped === true")
    await b.keys("#keys", "abc", "{enter}")
    await b.assert_see_in("#out", "enter:abc")
    await b.keys("#keys", "{mod+a}", "z")
    assert await b.script("document.getElementById('keys').value") == "z"
    assert [key_name(n) for n in ("esc", "UP", "F5", "f12", "x", "Custom", "page_down")] == ["Escape", "ArrowUp", "F5", "F12", "x", "Custom", "PageDown"]
    await b.click("#alerter")
    await b.wait_for_dialog()
    await b.assert_dialog_opened("Heads up")
    with pytest.raises(AssertionError):
        await b.assert_dialog_opened("Something else")
    await b.dismiss_dialogs().click("#confirmer")
    await b.wait_for_text("no")
    await b.accept_dialogs().click("#confirmer")
    await b.wait_for_text("yes")
    await b.accept_dialogs("Ada").click("#prompter")
    await b.wait_for_text("Ada")
    fresh = await b.manager.new_browser()
    with pytest.raises(AssertionError):
        await fresh.wait_for_dialog(0.1)


async def test_waiting(dusk):
    b = dusk
    await b.visit("/dusk/form")
    await b.click("#reveal")
    await b.wait_for("#late")
    await b.wait_for_text("Arrived")
    await b.wait_for_text_in("#late", "Arrived")
    await b.click("#gone")
    await b.wait_until_missing("#vanish")
    await b.wait_until("document.getElementById('late').textContent === 'Arrived'")
    await b.wait_until_missing_text("Going soon")
    await b.wait_for_link("Go elsewhere")
    await b.pause(10)
    await b.wait_for_reload()
    await b.wait_for_reload(lambda browser: browser.click_link("Go elsewhere"))
    await b.assert_path_is("/dusk/other")
    await b.visit("/dusk/form")
    for failing in (b.wait_for("#never", 0.2), b.wait_until_missing("#heading", 0.2), b.wait_for_text("never", 0.2), b.wait_for_location("/nowhere", 0.2), b.wait_until("false", 0.2)):
        with pytest.raises(Exception):
            await failing


async def test_cookies_sessions_and_users(dusk, app):
    b = dusk
    await b.visit("/dusk/form")
    await b.assert_has_cookie("plain")
    await b.assert_plain_cookie_value("plain", "cookie")
    await b.assert_cookie_missing("nothing")
    await b.cookie("secret", "shh")
    await b.assert_cookie_value("secret", "shh")
    assert await b.plain_cookie("secret") != "shh"                                                      # stored encrypted
    assert await b.cookie("plain") is None and await b.cookie("absent") is None                          # a plain cookie is not a valid encrypted one
    await b.delete_cookie("secret")
    await b.assert_cookie_missing("secret")
    for failing in (b.assert_has_cookie("nothing"), b.assert_cookie_missing("plain"), b.assert_cookie_value("plain", "x"), b.assert_plain_cookie_value("plain", "other")):
        with pytest.raises(AssertionError):
            await failing
    await b.clear_cookies()
    await b.assert_cookie_missing("plain")
    ada = await User.create({"name": "Ada", "email": "ada@example.com", "password": "x"})
    await b.assert_guest()
    await b.login_as(ada)
    await b.assert_authenticated()
    await b.assert_authenticated_as(ada)
    await b.assert_authenticated_as(ada.id)
    assert (await b.current_user())["class"] == "User"
    await b.visit("/dusk/whoami")
    await b.assert_see_in("#who", "Ada")
    with pytest.raises(AssertionError):
        await b.assert_guest()
    with pytest.raises(AssertionError):
        await b.assert_authenticated_as(999)
    await b.logout()
    await b.assert_guest()
    with pytest.raises(AssertionError):
        await b.assert_authenticated()
    await b.login_as(ada.id, "web")
    await b.assert_authenticated("web")
    await b.logout("web")
    with pytest.raises(AssertionError):
        await b.login_as(99999)
    first, second = await b.manager.new_browser(), await b.manager.new_browser()
    await first.login_as(ada)
    await first.assert_authenticated()
    await second.assert_guest()                                                                         # each browser has its own cookies


async def test_evidence_and_the_console(dusk, tmp_path):
    b = dusk
    await b.visit("/dusk/form")
    await b.screenshot("form")
    assert (tmp_path / "shots" / "form.png").stat().st_size > 1000
    await b.store_console_log("form")
    log = json.loads((tmp_path / "console" / "form.log").read_text())
    assert {"type": "log", "message": "page loaded"} in log
    await b.store_source("form")
    assert "Form page" in (tmp_path / "console" / "form.txt").read_text()
    await b.assert_console_has("page loaded")
    with pytest.raises(AssertionError):
        await b.assert_console_has("never logged")
    with pytest.raises(AssertionError):
        await b.assert_console_clean()
    await b.visit("/dusk/other")
    b.console_messages.clear()
    await b.assert_console_clean()
    await b.resize(500, 400)
    assert await b.script("innerWidth") == 500
    await b.maximize()
    assert await b.script("innerWidth") == 1920


async def test_the_server_and_manager_lifecycles(app, client, monkeypatch):
    import uvicorn

    server = DuskServer(app)
    assert server.url == f"http://127.0.0.1:{server.port}"
    await server.stop()                                                                                 # never started
    await server.start()
    clash = DuskServer(app, port=server.port)
    with pytest.raises(OSError):
        await clash.start()                                                                              # the port is taken
    await server.stop()
    await server.stop()

    async def instantly(self, sockets=None):
        return None

    monkeypatch.setattr(uvicorn.Server, "serve", instantly)
    with pytest.raises(RuntimeError, match="stopped before it started"):
        await DuskServer(app).start()
    monkeypatch.undo()
    manager = BrowserManager(app, "http://127.0.0.1:9", wait=1)
    await manager.stop()                                                                                 # never started
    await manager.start()
    seen = []

    async def two_users(first, second):
        seen.append((first is not second, len(manager.browsers)))
        return "async"

    assert await manager.browse(two_users) == "async"
    assert await manager.browse(lambda only: seen.append(("sync", len(manager.browsers))) or "sync") == "sync"
    assert seen == [(True, 2), ("sync", 1)] and manager.browsers == []
    await manager.new_browser()
    await manager.stop()
    assert manager.browsers == []


async def test_the_dusk_commands(tmp_path, monkeypatch):
    import io
    import subprocess

    from kitsune.console.command import Output
    from kitsune.dusk import DuskServiceProvider
    from kitsune.foundation import Application

    app = Application.configure(tmp_path / "project").with_config({"session.driver": "array"}).create()
    app.register(DuskServiceProvider)
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda command, **kwargs: calls.append((command[1:], kwargs.get("cwd"))) or 0)

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    code, out = await run("dusk:install")
    root = tmp_path / "project" / "tests" / "browser"
    assert code == 0 and "installed" in out and (root / "conftest.py").is_file() and (root / "test_example.py").is_file() and (root / "screenshots" / ".gitignore").is_file()
    code, out = await run("dusk:install")
    assert "already exists" in out
    await run("dusk:install", "--force")
    code, out = await run("dusk:page", "Login")
    assert code == 0 and "created" in out and "class LoginPage" not in (root / "pages" / "login.py").read_text() and "class Login(Page)" in (root / "pages" / "login.py").read_text()
    assert (root / "pages" / "__init__.py").is_file() and (root / "__init__.py").is_file()
    assert (await run("dusk:page", "Login"))[0] == 1
    assert (await run("dusk:page", "bad name!"))[0] == 1 and (await run("dusk:page", "9lives"))[0] == 1
    code, out = await run("dusk:component", "date_picker")
    assert code == 0 and "class DatePicker(Component)" in (root / "components" / "date_picker.py").read_text()
    for source in (root / "pages" / "login.py", root / "components" / "date_picker.py", root / "conftest.py", root / "test_example.py"):
        compile(source.read_text(), str(source), "exec")                                                  # everything generated is valid Python
    assert (await run("dusk:browsers"))[0] == 0 and calls[-1][0] == ["-m", "playwright", "install", "chromium"]
    assert (await run("dusk:browsers", "firefox"))[0] == 0 and calls[-1][0][-1] == "firefox"
    assert (await run("dusk", "--", "-x", "-k", "login"))[0] == 0 and calls[-1][0] == ["-m", "pytest", "tests/browser", "-x", "-k", "login"] and str(calls[-1][1]) == str(app.base_path())


async def test_the_login_routes_exist_everywhere_but_production(tmp_path):
    from kitsune.dusk import DuskServiceProvider
    from kitsune.foundation import Application

    def build(name, environment):
        built = Application.configure(tmp_path / name).with_config({"session.driver": "array", "app.env": environment}).create()
        built.register(DuskServiceProvider)
        return built

    assert build("local", "local").make("router").url("dusk.login", {"user_id": 1}).endswith("/_dusk/login/1")
    with pytest.raises(Exception):
        build("production", "production").make("router").url("dusk.login", {"user_id": 1})
