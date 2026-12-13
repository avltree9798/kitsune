"""Starting a real browser against the real application: ``DuskServer`` serves the ASGI app on a free port inside the test's event loop, and ``BrowserManager`` owns
Playwright, one browser process and a fresh context (cookies, storage) per ``Browser``."""

from __future__ import annotations

import asyncio
import inspect
import socket
from pathlib import Path
from typing import Any, Callable

from kitsune.dusk.browser import DEFAULT_WAIT, Browser


class DuskServer:
    """The application served by uvicorn on 127.0.0.1, in the current event loop (so the test and the server share the database connection)."""

    def __init__(self, app: Any, host: str = "127.0.0.1", port: int | None = None) -> None:
        self.app, self.host = app, host
        self.port = port or self._free_port(host)
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    @staticmethod
    def _free_port(host: str) -> int:
        with socket.socket() as probe:
            probe.bind((host, 0))
            return int(probe.getsockname()[1])

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def start(self) -> "DuskServer":
        import uvicorn

        with socket.socket() as probe:
            probe.bind((self.host, self.port))                       # fail here, clearly, if the port is taken (uvicorn would exit the whole process)
        self._server = uvicorn.Server(uvicorn.Config(self.app, host=self.host, port=self.port, log_level="warning", lifespan="off"))
        self._task = asyncio.ensure_future(self._server.serve())
        while not self._server.started:
            if self._task.done():
                self._task.result()                                  # raises whatever stopped it (an address already in use, for one)
                raise RuntimeError("The Dusk server stopped before it started.")
            await asyncio.sleep(0.02)
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            await self._task  # type: ignore[misc]
            self._server = self._task = None


class BrowserManager:
    def __init__(self, app: Any, base_url: str, headless: bool = True, browser: str = "chromium", screenshots: str | Path | None = None, console: str | Path | None = None,
                 wait: float = DEFAULT_WAIT, viewport: tuple[int, int] = (1280, 800)) -> None:
        self.app, self.base_url, self.headless, self.browser_name = app, base_url, headless, browser
        self.screenshots, self.console, self.wait, self.viewport = screenshots, console, wait, viewport
        self._playwright: Any = None
        self._browser: Any = None
        self.browsers: list[Browser] = []

    async def start(self) -> "BrowserManager":
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        self._browser = await getattr(self._playwright, self.browser_name).launch(headless=self.headless)
        return self

    async def new_browser(self) -> Browser:
        context = await self._browser.new_context(viewport={"width": self.viewport[0], "height": self.viewport[1]}, base_url=self.base_url)
        browser = Browser(await context.new_page(), context, self.base_url, self.app, self.screenshots, self.console, self.wait)
        self.browsers.append(browser)
        return browser

    async def browse(self, callback: Callable[..., Any]) -> Any:
        """``await manager.browse(lambda first, second: ...)``: one isolated browser per parameter of the callback (so two users can interact)."""
        count = len(inspect.signature(callback).parameters)
        opened = [await self.new_browser() for _ in range(count)]
        try:
            result = callback(*opened)
            return await result if inspect.isawaitable(result) else result
        finally:
            for browser in opened:
                await browser.close()
                self.browsers.remove(browser)

    async def stop(self) -> None:
        for browser in list(self.browsers):
            await browser.close()
        self.browsers.clear()
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
