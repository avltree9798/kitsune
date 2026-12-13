from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

from kitsune.foundation.provider import ServiceProvider

CONFTEST = '''"""Browser tests: the application is served on a real port and driven by a real browser (Playwright)."""
import pytest_asyncio

from kitsune.dusk import DuskServer, BrowserManager
from kitsune.testing import make_client


@pytest_asyncio.fixture
async def browse():
    from bootstrap.app import app

    async with make_client(app):
        server = await DuskServer(app).start()
        manager = await BrowserManager(app, server.url, screenshots="tests/browser/screenshots", console="tests/browser/console").start()
        try:
            yield manager.browse
        finally:
            await manager.stop()
            await server.stop()
'''

EXAMPLE = '''async def test_the_welcome_page_loads(browse):
    async def scenario(browser):
        await browser.visit("/")
        await browser.assert_see("Kitsune")

    await browse(scenario)
'''

PAGE_STUB = '''from kitsune.dusk import Page


class {Class}(Page):
    def url(self) -> str:
        return "/"

    def assert_(self, browser):
        return browser.assert_path_is(self.url())

    def elements(self) -> dict[str, str]:
        return {{"@element": "#selector"}}
'''

COMPONENT_STUB = '''from kitsune.dusk import Component


class {Class}(Component):
    def selector(self) -> str:
        return "#component-selector"

    def assert_(self, browser):
        return browser.assert_visible(self.selector())

    def elements(self) -> dict[str, str]:
        return {{"@element": "#selector"}}
'''


def _commands() -> list[type]:
    from kitsune.console.command import Command
    from kitsune.support.str import Str

    class DuskInstall(Command):
        signature = "dusk:install {--force : Overwrite existing files}"
        description = "Create the tests/browser directory with its fixtures and an example test"
        boots_services = False

        async def handle(self) -> int:
            root = Path(self.app.base_path("tests", "browser"))
            for name, content in (("conftest.py", CONFTEST), ("test_example.py", EXAMPLE)):
                target = root / name
                if target.exists() and not self.option("force"):
                    self.error(f"{target.relative_to(self.app.base_path())} already exists.")
                    continue
                root.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
                self.info(f"{target.relative_to(self.app.base_path())} created successfully.")
            for folder in ("screenshots", "console"):
                (root / folder).mkdir(parents=True, exist_ok=True)
                (root / folder / ".gitignore").write_text("*\n!.gitignore\n")
            self.info("Dusk scaffolding installed. Run `shokunin dusk:browsers` once to download Chromium.")
            return 0

    class DuskBrowsers(Command):
        signature = "dusk:browsers {browser=chromium : The browser to download}"
        description = "Download the browser Dusk drives (Playwright's build of Chromium by default)"
        boots_services = False

        async def handle(self) -> int:
            return subprocess.call([sys.executable, "-m", "playwright", "install", self.argument("browser")])

    class Dusk(Command):
        signature = "dusk {args?* : Arguments passed to pytest}"
        description = "Run the browser tests in tests/browser"
        boots_services = False

        async def handle(self) -> int:
            import os

            env = dict(os.environ, APP_ENV="testing")
            return subprocess.call([sys.executable, "-m", "pytest", "tests/browser", *self.argument("args")], cwd=self.app.base_path(), env=env)

    class _Generator(Command):
        boots_services = False
        stub = ""
        folder = ""
        kind = ""

        async def handle(self) -> int:
            name = str(self.argument("name"))
            if not name.replace("_", "").isalnum() or name[0].isdigit():
                self.error(f'Invalid name "{name}".')
                return 1
            cls = Str.studly(name)
            target = Path(self.app.base_path("tests", "browser", self.folder, f"{Str.snake(cls)}.py"))
            if target.exists():
                self.error(f"{self.kind} already exists: {target.relative_to(self.app.base_path())}")
                return 1
            target.parent.mkdir(parents=True, exist_ok=True)
            for folder in (target.parent.parent, target.parent):
                if not (folder / "__init__.py").exists():
                    (folder / "__init__.py").write_text("")
            target.write_text(self.stub.format(Class=cls))
            self.info(f"{self.kind} [{target.relative_to(self.app.base_path())}] created successfully.")
            return 0

    class DuskPage(_Generator):
        signature = "dusk:page {name : The page class}"
        description = "Create a new Dusk page object"
        stub, folder, kind = PAGE_STUB, "pages", "Page"

    class DuskComponent(_Generator):
        signature = "dusk:component {name : The component class}"
        description = "Create a new Dusk component"
        stub, folder, kind = COMPONENT_STUB, "components", "Component"

    return [DuskInstall, DuskBrowsers, Dusk, DuskPage, DuskComponent]


class DuskServiceProvider(ServiceProvider):
    """Never register this in production: it exposes routes that sign anybody in."""

    def register(self) -> None:
        self.commands(_commands())

    def boot(self) -> None:
        if self.app.environment("production"):
            return
        router = self.app.make("router")
        controller = _Controller(self.app)
        with router.middleware("web"):
            router.get("/_dusk/login/{user_id}/{guard?}", controller.login).name("dusk.login")
            router.get("/_dusk/logout/{guard?}", controller.logout).name("dusk.logout")
            router.get("/_dusk/user/{guard?}", controller.user).name("dusk.user")


class _Controller:
    def __init__(self, app: Any) -> None:
        self.app = app

    def _guard(self, name: str | None) -> Any:
        return self.app.make("auth").guard(name)

    async def login(self, user_id: str, guard: str | None = None) -> Any:
        from kitsune.http.exceptions import HttpException

        user = await self._guard(guard).login_using_id(int(user_id) if user_id.isdigit() else user_id)
        if user is None:
            raise HttpException(404, f"No user [{user_id}].")
        return {"authenticated": True, "id": user.get_key()}

    async def logout(self, guard: str | None = None) -> Any:
        await self._guard(guard).logout()
        return {"authenticated": False}

    async def user(self, guard: str | None = None) -> Any:
        user = await self._guard(guard).user()
        return {"authenticated": user is not None, "id": user.get_key() if user is not None else None, "class": type(user).__name__ if user is not None else None}
