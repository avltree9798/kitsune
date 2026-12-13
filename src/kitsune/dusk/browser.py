"""``Browser``: Dusk's fluent browser API on top of a Playwright page. Every method that touches the page is a coroutine; every method returns the browser,
so a test reads as a story: ``await (await browser.visit("/login")).type("email", "ada@example.com").press("Login")`` (awaiting each step)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

DEFAULT_WAIT = 5.0


KEY_NAMES = {"mod": "ControlOrMeta", "ctrl": "Control", "control": "Control", "cmd": "Meta", "command": "Meta", "meta": "Meta", "shift": "Shift", "alt": "Alt", "esc": "Escape", "escape": "Escape", "enter": "Enter",
             "return": "Enter", "tab": "Tab", "space": "Space", "backspace": "Backspace", "delete": "Delete", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
             "home": "Home", "end": "End", "page_up": "PageUp", "page_down": "PageDown", "insert": "Insert"}


def key_name(name: str) -> str:
    """Dusk-style key names (``ctrl``, ``esc``, ``up``) as Playwright spells them; single characters and F-keys pass through."""
    lower = name.lower()
    return KEY_NAMES.get(lower, name if len(name) == 1 else name.upper() if re.fullmatch(r"[fF]\d+", name) else name.capitalize())


def _css_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class Browser:
    def __init__(self, page: Any, context: Any, base_url: str, app: Any = None, screenshots: str | Path | None = None, console: str | Path | None = None,
                 wait: float = DEFAULT_WAIT) -> None:
        self.page, self.context, self.base_url, self.app = page, context, base_url.rstrip("/"), app
        self.screenshots_dir, self.console_dir = (Path(screenshots) if screenshots else None), (Path(console) if console else None)
        self.default_wait = wait
        self.prefixes: list[str] = []
        self.current_page: Any = None
        self.components: list[Any] = []
        self.console_messages: list[dict[str, str]] = []
        self.dialogs: list[dict[str, str]] = []
        self._dialog_reply: tuple[bool, str | None] | None = None
        page.on("console", lambda message: self.console_messages.append({"type": message.type, "message": message.text}))
        page.on("dialog", lambda dialog: asyncio.ensure_future(self._on_dialog(dialog)))
        page.set_default_timeout(wait * 1000)

    # -- dialogs ------------------------------------------------------------------------------------------------------------------------
    async def _on_dialog(self, dialog: Any) -> None:
        self.dialogs.append({"type": dialog.type, "message": dialog.message})
        accept, text = self._dialog_reply if self._dialog_reply is not None else (True, None)
        if accept:
            await dialog.accept(text) if text is not None else await dialog.accept()
        else:
            await dialog.dismiss()

    def accept_dialogs(self, text: str | None = None) -> "Browser":
        """Answer every JavaScript alert, confirm and prompt from now on (the default is to accept)."""
        self._dialog_reply = (True, text)
        return self

    def dismiss_dialogs(self) -> "Browser":
        self._dialog_reply = (False, None)
        return self

    # -- selectors ---------------------------------------------------------------------------------------------------------------------------
    def resolve(self, selector: str) -> str:
        """``@name`` becomes ``[dusk="name"]``; page and component shortcuts apply; the current scope prefixes the result."""
        if selector.startswith("@"):
            for source in [*self.components[::-1], self.current_page]:
                elements = source.elements() if source is not None else {}
                if selector in elements:
                    selector = elements[selector]
                    break
            else:
                selector = f'[dusk="{selector[1:]}"]'
        return " ".join([*self.prefixes, selector]) if self.prefixes else selector

    def _locator(self, selector: str) -> Any:
        return self.page.locator(self.resolve(selector)).first

    async def _field(self, field: str, kinds: tuple[str, ...] = ("input", "textarea", "select")) -> Any:
        """Find a form field by id, name, ``@dusk`` name or CSS (in that order), as Dusk does."""
        candidates = [f"#{field}" if re.fullmatch(r"[A-Za-z][\w:-]*", field) else field, *[f"{kind}[name='{_css_string(field)}']" for kind in kinds], field]
        for candidate in candidates:
            locator = self._locator(candidate)
            if await self.page.locator(self.resolve(candidate)).count():
                return locator
        raise AssertionError(f"Could not find a field matching [{field}].")

    # -- navigation ------------------------------------------------------------------------------------------------------------------------
    def url_for(self, path: str) -> str:
        return path if re.match(r"^[a-z]+://", path) else f"{self.base_url}/{path.lstrip('/')}"

    async def visit(self, target: Any) -> "Browser":
        if isinstance(target, str):
            self.current_page = None
            await self.page.goto(self.url_for(target))
        else:
            await self.page.goto(self.url_for(target.url()))
            self.current_page = target
            await self._maybe(target.assert_, self)
        return self

    async def visit_route(self, name: str, parameters: dict[str, Any] | None = None) -> "Browser":
        return await self.visit(self.app.make("router").url(name, parameters or {}))

    async def on(self, page: Any) -> "Browser":
        """Treat the browser as being on ``page`` already (after a click that navigated)."""
        self.current_page = page
        await self._maybe(page.assert_, self)
        return self

    async def within(self, target: str | Any, callback: Callable[["Browser"], Any]) -> "Browser":
        """Run ``callback`` with every selector scoped to a CSS selector or to a component."""
        selector = target if isinstance(target, str) else target.selector()
        self.prefixes.append(self.resolve(selector) if not self.prefixes else selector)
        if not isinstance(target, str):
            self.components.append(target)
            await self._maybe(target.assert_, self)
        try:
            await self._maybe(callback, self)
        finally:
            self.prefixes.pop()
            if not isinstance(target, str):
                self.components.pop()
        return self

    with_ = within

    async def _maybe(self, callback: Callable[..., Any], *args: Any) -> Any:
        result = callback(*args)
        return await result if inspect.isawaitable(result) else result

    async def back(self) -> "Browser":
        await self.page.go_back()
        return self

    async def forward(self) -> "Browser":
        await self.page.go_forward()
        return self

    async def refresh(self) -> "Browser":
        await self.page.reload()
        return self

    async def resize(self, width: int, height: int) -> "Browser":
        await self.page.set_viewport_size({"width": width, "height": height})
        return self

    async def maximize(self) -> "Browser":
        return await self.resize(1920, 1080)

    async def pause(self, milliseconds: float) -> "Browser":
        await asyncio.sleep(milliseconds / 1000)
        return self

    # -- interacting ------------------------------------------------------------------------------------------------------------------------
    async def click(self, selector: str | None = None) -> "Browser":
        await (self.page.locator(" ".join(self.prefixes)).first if selector is None else self._locator(selector)).click()
        return self

    async def double_click(self, selector: str | None = None) -> "Browser":
        await (self.page.locator(" ".join(self.prefixes)).first if selector is None else self._locator(selector)).dblclick()
        return self

    async def right_click(self, selector: str | None = None) -> "Browser":
        await (self.page.locator(" ".join(self.prefixes)).first if selector is None else self._locator(selector)).click(button="right")
        return self

    async def click_link(self, text: str) -> "Browser":
        scope = self.page.locator(" ".join(self.prefixes)) if self.prefixes else self.page
        await scope.locator("a", has_text=text).first.click()
        return self

    async def press(self, button: str) -> "Browser":
        """Click a button by its text, value, name, id or CSS selector."""
        scope = self.page.locator(" ".join(self.prefixes)) if self.prefixes else self.page
        for candidate in (scope.get_by_role("button", name=button, exact=False), scope.locator(f"input[type=submit][value='{_css_string(button)}'], input[type=button][value='{_css_string(button)}']"),
                          scope.locator(f"button[name='{_css_string(button)}'], #{button}" if re.fullmatch(r"[A-Za-z][\w-]*", button) else f"button[name='{_css_string(button)}']")):
            if await candidate.count():
                await candidate.first.click()
                return self
        await self._locator(button).click()
        return self

    async def type(self, field: str, value: str) -> "Browser":
        await (await self._field(field)).fill(value)
        return self

    async def type_slowly(self, field: str, value: str, pause: int = 100) -> "Browser":
        locator = await self._field(field)
        await locator.fill("")
        await locator.press_sequentially(value, delay=pause)
        return self

    async def append(self, field: str, value: str) -> "Browser":
        await (await self._field(field)).press_sequentially(value)
        return self

    async def clear(self, field: str) -> "Browser":
        await (await self._field(field)).fill("")
        return self

    async def value(self, selector: str, value: str | None = None) -> Any:
        """Read the value of an input, or set it when ``value`` is given (then the browser is returned)."""
        locator = await self._field(selector)
        if value is None:
            return await locator.input_value()
        await locator.fill(value)
        return self

    async def select(self, field: str, value: str | None = None) -> "Browser":
        locator = await self._field(field, ("select",))
        if value is None:
            options = await locator.locator("option:not([disabled])").evaluate_all("els => els.map(e => e.value)")
            value = options[0] if options else ""
        await locator.select_option(value=str(value))
        return self

    async def check(self, field: str, value: str | None = None) -> "Browser":
        await (await self._checkable(field, value)).check()
        return self

    async def uncheck(self, field: str, value: str | None = None) -> "Browser":
        await (await self._checkable(field, value)).uncheck()
        return self

    async def radio(self, field: str, value: str) -> "Browser":
        await self._locator(f"input[type=radio][name='{_css_string(field)}'][value='{_css_string(value)}']").check()
        return self

    async def _checkable(self, field: str, value: str | None) -> Any:
        if value is not None:
            return self._locator(f"input[type=checkbox][name='{_css_string(field)}'][value='{_css_string(value)}']")
        return await self._field(field, ("input",))

    async def attach(self, field: str, path: str | Path) -> "Browser":
        await (await self._field(field, ("input",))).set_input_files(str(path))
        return self

    async def keys(self, selector: str, *keys: str) -> "Browser":
        """``keys("input", "hello", "{enter}")``: text is typed, ``{name}`` presses that key (``{ctrl+a}`` for chords)."""
        locator = self._locator(selector)
        for key in keys:
            token = re.fullmatch(r"\{(.+)\}", key)
            if token:
                await locator.press("+".join(key_name(part) for part in token.group(1).split("+")))
            else:
                await locator.press_sequentially(key)
        return self

    async def hover(self, selector: str) -> "Browser":
        await self._locator(selector).hover()
        return self

    mouseover = hover

    async def drag(self, source: str, target: str) -> "Browser":
        await self._locator(source).drag_to(self._locator(target))
        return self

    async def scroll_to(self, selector: str) -> "Browser":
        await self._locator(selector).scroll_into_view_if_needed()
        return self

    async def focus(self, selector: str) -> "Browser":
        await self._locator(selector).focus()
        return self

    async def script(self, expression: str, argument: Any = None) -> Any:
        """Evaluate JavaScript in the page and return the result: an expression, or a function (``"(x) => x * 2"``) with one JSON-able argument."""
        return await self.page.evaluate(expression, argument)

    async def text(self, selector: str) -> str:
        return (await self._locator(selector).inner_text()).strip()

    async def attribute(self, selector: str, name: str) -> str | None:
        return await self._locator(selector).get_attribute(name)

    async def source(self) -> str:
        return await self.page.content()

    async def url(self) -> str:
        return self.page.url

    async def title(self) -> str:
        return await self.page.title()

    async def elements(self, selector: str) -> int:
        return await self.page.locator(self.resolve(selector)).count()

    # -- waiting -----------------------------------------------------------------------------------------------------------------------------
    def _ms(self, seconds: float | None) -> float:
        return (self.default_wait if seconds is None else seconds) * 1000

    async def wait_for(self, selector: str, seconds: float | None = None) -> "Browser":
        await self.page.locator(self.resolve(selector)).first.wait_for(state="visible", timeout=self._ms(seconds))
        return self

    async def wait_until_missing(self, selector: str, seconds: float | None = None) -> "Browser":
        await self.page.locator(self.resolve(selector)).first.wait_for(state="hidden", timeout=self._ms(seconds))
        return self

    async def wait_for_text(self, text: str, seconds: float | None = None) -> "Browser":
        await self.page.locator(" ".join(self.prefixes) or "body").get_by_text(text).first.wait_for(state="visible", timeout=self._ms(seconds))
        return self

    async def wait_for_text_in(self, selector: str, text: str, seconds: float | None = None) -> "Browser":
        await self.page.locator(self.resolve(selector)).get_by_text(text).first.wait_for(state="visible", timeout=self._ms(seconds))
        return self

    async def wait_until_missing_text(self, text: str, seconds: float | None = None) -> "Browser":
        await self.page.locator(" ".join(self.prefixes) or "body").get_by_text(text).first.wait_for(state="hidden", timeout=self._ms(seconds))
        return self

    async def wait_for_link(self, text: str, seconds: float | None = None) -> "Browser":
        await self.page.locator("a", has_text=text).first.wait_for(state="visible", timeout=self._ms(seconds))
        return self

    async def wait_for_location(self, path: str, seconds: float | None = None) -> "Browser":
        await self.page.wait_for_url(lambda url: urlparse(url).path == path or url == path, timeout=self._ms(seconds))
        return self

    async def wait_for_route(self, name: str, parameters: dict[str, Any] | None = None, seconds: float | None = None) -> "Browser":
        return await self.wait_for_location(urlparse(self.app.make("router").url(name, parameters or {})).path, seconds)

    async def wait_until(self, expression: str, seconds: float | None = None) -> "Browser":
        await self.page.wait_for_function(expression, timeout=self._ms(seconds))
        return self

    async def wait_for_reload(self, callback: Callable[["Browser"], Any] | None = None, seconds: float | None = None) -> "Browser":
        """Run ``callback`` (default: refresh) and wait until the page has loaded again."""
        async with self.page.expect_navigation(timeout=self._ms(seconds)):
            await self._maybe(callback if callback is not None else (lambda b: b.refresh()), self)
        return self

    async def wait_for_dialog(self, seconds: float | None = None) -> "Browser":
        deadline = asyncio.get_running_loop().time() + (self.default_wait if seconds is None else seconds)
        while not self.dialogs:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("No JavaScript dialog opened in time.")
            await asyncio.sleep(0.02)
        return self

    async def when_available(self, selector: str, callback: Callable[["Browser"], Any], seconds: float | None = None) -> "Browser":
        await self.wait_for(selector, seconds)
        return await self.within(selector, callback)

    # -- cookies and session --------------------------------------------------------------------------------------------------------------------------
    async def _cookie_jar(self) -> dict[str, dict[str, Any]]:
        return {c["name"]: c for c in await self.context.cookies()}

    async def plain_cookie(self, name: str, value: str | None = None) -> Any:
        if value is None:
            cookie = (await self._cookie_jar()).get(name)
            return cookie["value"] if cookie else None
        host = urlparse(self.base_url).hostname or "127.0.0.1"
        await self.context.add_cookies([{"name": name, "value": value, "domain": host, "path": "/"}])
        return self

    async def cookie(self, name: str, value: str | None = None) -> Any:
        """Cookies the application encrypts: setting one encrypts it, reading one decrypts it (``None`` when absent or unreadable)."""
        crypt = self.app.make("crypt")
        if value is not None:
            return await self.plain_cookie(name, crypt.encrypt_string(value))
        raw = await self.plain_cookie(name)
        if raw is None:
            return None
        try:
            return crypt.decrypt_string(raw)
        except Exception:
            return None

    async def delete_cookie(self, name: str) -> "Browser":
        await self.context.clear_cookies(name=name)
        return self

    async def clear_cookies(self) -> "Browser":
        await self.context.clear_cookies()
        return self

    async def login_as(self, user: Any, guard: str | None = None) -> "Browser":
        """Sign ``user`` in by calling the application's ``/_dusk/login`` route with the browser's own cookie jar."""
        identifier = user if isinstance(user, (int, str)) else user.get_key()
        response = await self.context.request.get(f"{self.base_url}/_dusk/login/{identifier}" + (f"/{guard}" if guard else ""))
        assert response.ok, f"Could not sign in as [{identifier}]: {response.status}"
        return self

    async def logout(self, guard: str | None = None) -> "Browser":
        await self.context.request.get(f"{self.base_url}/_dusk/logout" + (f"/{guard}" if guard else ""))
        return self

    async def current_user(self, guard: str | None = None) -> dict[str, Any]:
        response = await self.context.request.get(f"{self.base_url}/_dusk/user" + (f"/{guard}" if guard else ""))
        return await response.json()

    # -- evidence ----------------------------------------------------------------------------------------------------------------------------------
    async def screenshot(self, name: str) -> "Browser":
        directory = self.screenshots_dir or Path("tests/browser/screenshots")
        directory.mkdir(parents=True, exist_ok=True)
        await self.page.screenshot(path=str(directory / f"{name}.png"))
        return self

    async def store_console_log(self, name: str) -> "Browser":
        directory = self.console_dir or Path("tests/browser/console")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.log").write_text(json.dumps(self.console_messages, indent=2))
        return self

    async def store_source(self, name: str) -> "Browser":
        directory = self.console_dir or Path("tests/browser/source")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.txt").write_text(await self.page.content())
        return self

    async def close(self) -> None:
        await self.context.close()

    # -- assertions: the page -----------------------------------------------------------------------------------------------------------------------
    def _parsed(self) -> Any:
        return urlparse(self.page.url)

    async def assert_title(self, title: str) -> "Browser":
        actual = await self.page.title()
        assert actual == title, f"Expected title [{title}] but saw [{actual}]."
        return self

    async def assert_title_contains(self, text: str) -> "Browser":
        actual = await self.page.title()
        assert text in actual, f"Expected title to contain [{text}] but saw [{actual}]."
        return self

    async def assert_url_is(self, url: str) -> "Browser":
        assert self.page.url.rstrip("/") == self.url_for(url).rstrip("/") or self.page.url == url, f"Expected URL [{url}] but at [{self.page.url}]."
        return self

    async def assert_scheme_is(self, scheme: str) -> "Browser":
        assert self._parsed().scheme == scheme, f"Expected scheme [{scheme}] but saw [{self._parsed().scheme}]."
        return self

    async def assert_host_is(self, host: str) -> "Browser":
        assert self._parsed().hostname == host, f"Expected host [{host}] but saw [{self._parsed().hostname}]."
        return self

    async def assert_port_is(self, port: int | str) -> "Browser":
        assert str(self._parsed().port) == str(port), f"Expected port [{port}] but saw [{self._parsed().port}]."
        return self

    async def assert_path_is(self, path: str) -> "Browser":
        assert self._parsed().path == path, f"Expected path [{path}] but at [{self._parsed().path}]."
        return self

    async def assert_path_is_not(self, path: str) -> "Browser":
        assert self._parsed().path != path, f"Did not expect to be at [{path}]."
        return self

    async def assert_path_begins_with(self, prefix: str) -> "Browser":
        assert self._parsed().path.startswith(prefix), f"Expected the path to begin with [{prefix}] but at [{self._parsed().path}]."
        return self

    async def assert_path_ends_with(self, suffix: str) -> "Browser":
        assert self._parsed().path.endswith(suffix), f"Expected the path to end with [{suffix}] but at [{self._parsed().path}]."
        return self

    async def assert_path_contains(self, text: str) -> "Browser":
        assert text in self._parsed().path, f"Expected the path to contain [{text}] but at [{self._parsed().path}]."
        return self

    async def assert_route_is(self, name: str, parameters: dict[str, Any] | None = None) -> "Browser":
        return await self.assert_path_is(urlparse(self.app.make("router").url(name, parameters or {})).path)

    async def assert_fragment_is(self, fragment: str) -> "Browser":
        assert self._parsed().fragment == fragment, f"Expected fragment [{fragment}] but saw [{self._parsed().fragment}]."
        return self

    async def assert_query_string_has(self, name: str, value: str | None = None) -> "Browser":
        query = parse_qs(self._parsed().query)
        assert name in query, f"Query string is missing [{name}]."
        if value is not None:
            assert value in query[name], f"Query string [{name}] is {query[name]}, not [{value}]."
        return self

    async def assert_query_string_missing(self, name: str) -> "Browser":
        assert name not in parse_qs(self._parsed().query), f"Query string unexpectedly has [{name}]."
        return self

    async def assert_has_cookie(self, name: str) -> "Browser":
        assert name in await self._cookie_jar(), f"Did not find cookie [{name}]."
        return self

    async def assert_cookie_missing(self, name: str) -> "Browser":
        assert name not in await self._cookie_jar(), f"Found unexpected cookie [{name}]."
        return self

    async def assert_cookie_value(self, name: str, value: str) -> "Browser":
        actual = await self.cookie(name)
        assert actual == value, f"Cookie [{name}] has value [{actual}], not [{value}]."
        return self

    async def assert_plain_cookie_value(self, name: str, value: str) -> "Browser":
        actual = await self.plain_cookie(name)
        assert actual == value, f"Cookie [{name}] has value [{actual}], not [{value}]."
        return self

    async def assert_source_has(self, text: str) -> "Browser":
        assert text in await self.page.content(), f"Did not find [{text}] in the page source."
        return self

    async def assert_source_missing(self, text: str) -> "Browser":
        assert text not in await self.page.content(), f"Found unexpected [{text}] in the page source."
        return self

    async def assert_script(self, expression: str, expected: Any = True) -> "Browser":
        actual = await self.page.evaluate(expression)
        assert actual == expected, f"Script returned [{actual!r}], expected [{expected!r}]."
        return self

    async def assert_dialog_opened(self, message: str) -> "Browser":
        assert any(d["message"] == message for d in self.dialogs), f"No dialog with the message [{message}] was opened (saw {[d['message'] for d in self.dialogs]})."
        return self

    async def assert_authenticated(self, guard: str | None = None) -> "Browser":
        assert (await self.current_user(guard)).get("authenticated"), "Expected to be authenticated."
        return self

    async def assert_guest(self, guard: str | None = None) -> "Browser":
        assert not (await self.current_user(guard)).get("authenticated"), "Expected to be a guest."
        return self

    async def assert_authenticated_as(self, user: Any, guard: str | None = None) -> "Browser":
        identifier = user if isinstance(user, (int, str)) else user.get_key()
        info = await self.current_user(guard)
        assert info.get("authenticated") and str(info.get("id")) == str(identifier), f"Expected to be authenticated as [{identifier}], saw {info}."
        return self

    # -- assertions: content ---------------------------------------------------------------------------------------------------------------------------
    async def _scope_text(self) -> str:
        return await self.page.locator(" ".join(self.prefixes) or "body").first.inner_text()

    async def assert_see(self, text: str) -> "Browser":
        body = await self._scope_text()
        assert text.lower() in body.lower() or text in body, f"Did not see [{text}] in the text of the page."
        return self

    async def assert_dont_see(self, text: str) -> "Browser":
        assert text.lower() not in (await self._scope_text()).lower(), f"Saw unexpected [{text}] in the text of the page."
        return self

    async def assert_see_in(self, selector: str, text: str) -> "Browser":
        actual = await self._locator(selector).inner_text()
        assert text.lower() in actual.lower(), f"Did not see [{text}] within [{selector}] (which says [{actual.strip()}])."
        return self

    async def assert_dont_see_in(self, selector: str, text: str) -> "Browser":
        actual = await self._locator(selector).inner_text()
        assert text.lower() not in actual.lower(), f"Saw unexpected [{text}] within [{selector}]."
        return self

    async def assert_see_anything_in(self, selector: str) -> "Browser":
        assert (await self._locator(selector).inner_text()).strip(), f"Expected [{selector}] to contain text."
        return self

    async def assert_see_nothing_in(self, selector: str) -> "Browser":
        assert not (await self._locator(selector).inner_text()).strip(), f"Expected [{selector}] to be empty."
        return self

    async def assert_see_link(self, text: str) -> "Browser":
        found = await self.page.locator(" ".join([*self.prefixes, "a"]), has_text=text).count()
        assert found, f"Did not see a link containing [{text}]."
        return self

    async def assert_dont_see_link(self, text: str) -> "Browser":
        found = await self.page.locator(" ".join([*self.prefixes, "a"]), has_text=text).count()
        assert not found, f"Saw an unexpected link containing [{text}]."
        return self

    # -- assertions: form state ------------------------------------------------------------------------------------------------------------------------
    async def assert_input_value(self, field: str, value: str) -> "Browser":
        actual = await (await self._field(field)).input_value()
        assert actual == value, f"The value of [{field}] is [{actual}], not [{value}]."
        return self

    async def assert_input_value_is_not(self, field: str, value: str) -> "Browser":
        actual = await (await self._field(field)).input_value()
        assert actual != value, f"The value of [{field}] is unexpectedly [{value}]."
        return self

    async def assert_value(self, selector: str, value: str) -> "Browser":
        return await self.assert_input_value(selector, value)

    async def assert_value_is_not(self, selector: str, value: str) -> "Browser":
        return await self.assert_input_value_is_not(selector, value)

    async def assert_checked(self, field: str, value: str | None = None) -> "Browser":
        assert await (await self._checkable(field, value)).is_checked(), f"[{field}] is not checked."
        return self

    async def assert_not_checked(self, field: str, value: str | None = None) -> "Browser":
        assert not await (await self._checkable(field, value)).is_checked(), f"[{field}] is unexpectedly checked."
        return self

    async def assert_radio_selected(self, field: str, value: str) -> "Browser":
        assert await self._locator(f"input[type=radio][name='{_css_string(field)}'][value='{_css_string(value)}']").is_checked(), f"Radio [{field}] is not [{value}]."
        return self

    async def assert_radio_not_selected(self, field: str, value: str) -> "Browser":
        assert not await self._locator(f"input[type=radio][name='{_css_string(field)}'][value='{_css_string(value)}']").is_checked(), f"Radio [{field}] is unexpectedly [{value}]."
        return self

    async def assert_selected(self, field: str, value: str) -> "Browser":
        actual = await (await self._field(field, ("select",))).input_value()
        assert actual == str(value), f"[{field}] has [{actual}] selected, not [{value}]."
        return self

    async def assert_not_selected(self, field: str, value: str) -> "Browser":
        actual = await (await self._field(field, ("select",))).input_value()
        assert actual != str(value), f"[{field}] unexpectedly has [{value}] selected."
        return self

    async def _option_values(self, field: str) -> list[str]:
        return await (await self._field(field, ("select",))).locator("option").evaluate_all("els => els.map(e => e.value)")

    async def assert_select_has_options(self, field: str, values: list[str]) -> "Browser":
        options = await self._option_values(field)
        missing = [v for v in values if str(v) not in options]
        assert not missing, f"[{field}] is missing the options {missing}."
        return self

    async def assert_select_missing_options(self, field: str, values: list[str]) -> "Browser":
        options = await self._option_values(field)
        present = [v for v in values if str(v) in options]
        assert not present, f"[{field}] unexpectedly has the options {present}."
        return self

    async def assert_select_has_option(self, field: str, value: str) -> "Browser":
        return await self.assert_select_has_options(field, [value])

    async def assert_select_missing_option(self, field: str, value: str) -> "Browser":
        return await self.assert_select_missing_options(field, [value])

    async def assert_attribute(self, selector: str, name: str, value: str) -> "Browser":
        actual = await self._locator(selector).get_attribute(name)
        assert actual == value, f"The [{name}] attribute of [{selector}] is [{actual}], not [{value}]."
        return self

    async def assert_attribute_contains(self, selector: str, name: str, value: str) -> "Browser":
        actual = await self._locator(selector).get_attribute(name) or ""
        assert value in actual, f"The [{name}] attribute of [{selector}] is [{actual}], which lacks [{value}]."
        return self

    async def assert_attribute_doesnt_contain(self, selector: str, name: str, value: str) -> "Browser":
        actual = await self._locator(selector).get_attribute(name) or ""
        assert value not in actual, f"The [{name}] attribute of [{selector}] unexpectedly contains [{value}]."
        return self

    async def assert_aria_attribute(self, selector: str, name: str, value: str) -> "Browser":
        return await self.assert_attribute(selector, f"aria-{name}", value)

    async def assert_data_attribute(self, selector: str, name: str, value: str) -> "Browser":
        return await self.assert_attribute(selector, f"data-{name}", value)

    # -- assertions: elements ------------------------------------------------------------------------------------------------------------------------
    async def assert_present(self, selector: str) -> "Browser":
        assert await self.page.locator(self.resolve(selector)).count(), f"Element [{selector}] is not present."
        return self

    async def assert_not_present(self, selector: str) -> "Browser":
        assert not await self.page.locator(self.resolve(selector)).count(), f"Element [{selector}] is unexpectedly present."
        return self

    async def assert_visible(self, selector: str) -> "Browser":
        assert await self._locator(selector).is_visible(), f"Element [{selector}] is not visible."
        return self

    async def assert_missing(self, selector: str) -> "Browser":
        assert not (await self.page.locator(self.resolve(selector)).count() and await self._locator(selector).is_visible()), f"Element [{selector}] is unexpectedly visible."
        return self

    async def assert_in_viewport(self, selector: str) -> "Browser":
        inside = await self._locator(selector).evaluate("el => { const r = el.getBoundingClientRect(); return r.top >= 0 && r.left >= 0 && r.bottom <= innerHeight && r.right <= innerWidth; }")
        assert inside, f"Element [{selector}] is not in the viewport."
        return self

    async def assert_enabled(self, field: str) -> "Browser":
        assert await (await self._field(field)).is_enabled(), f"[{field}] is not enabled."
        return self

    async def assert_disabled(self, field: str) -> "Browser":
        assert await (await self._field(field)).is_disabled(), f"[{field}] is not disabled."
        return self

    async def assert_button_enabled(self, button: str) -> "Browser":
        assert await self._button(button).is_enabled(), f"Button [{button}] is not enabled."
        return self

    async def assert_button_disabled(self, button: str) -> "Browser":
        assert await self._button(button).is_disabled(), f"Button [{button}] is not disabled."
        return self

    def _button(self, button: str) -> Any:
        scope = self.page.locator(" ".join(self.prefixes)) if self.prefixes else self.page
        return scope.locator("button, input[type=submit], input[type=button]").filter(has_text=re.compile(re.escape(button))).first

    async def assert_focused(self, field: str) -> "Browser":
        assert await (await self._field(field)).evaluate("el => el === document.activeElement"), f"[{field}] is not focused."
        return self

    async def assert_not_focused(self, field: str) -> "Browser":
        assert not await (await self._field(field)).evaluate("el => el === document.activeElement"), f"[{field}] is unexpectedly focused."
        return self

    async def assert_element_count(self, selector: str, count: int) -> "Browser":
        actual = await self.page.locator(self.resolve(selector)).count()
        assert actual == count, f"Expected {count} elements matching [{selector}] but found {actual}."
        return self

    async def assert_console_has(self, text: str) -> "Browser":
        assert any(text in m["message"] for m in self.console_messages), f"No console message contains [{text}]."
        return self

    async def assert_console_clean(self) -> "Browser":
        errors = [m for m in self.console_messages if m["type"] == "error"]
        assert not errors, f"The console has errors: {errors}"
        return self
