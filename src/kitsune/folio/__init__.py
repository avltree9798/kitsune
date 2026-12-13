"""Folio: page-based routing. Every Blade view under ``resources/views/pages`` is a page, and its path is its URL:

    pages/index.blade.html           /
    pages/about.blade.html           /about
    pages/users/index.blade.html     /users
    pages/users/[id].blade.html      /users/{id}           (``id`` is a variable in the view)
    pages/users/[User].blade.html    /users/{user}         (the model is loaded; 404 when it does not exist)
    pages/posts/[Post:slug].blade.html                     (loaded by its ``slug`` column)
    pages/docs/[...path].blade.html  /docs/anything/below  (``path`` holds the rest of the URL)

A page can say ``@middleware('auth', 'verified')`` and ``@name('users.show')``. Register ``kitsune.folio.FolioServiceProvider``.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kitsune.foundation.provider import ServiceProvider
from kitsune.support.str import Str

EXTENSION = ".blade.html"
SEGMENT = re.compile(r"^\[(\.\.\.)?(?:([A-Za-z_][A-Za-z0-9_]*)(?::([A-Za-z_][A-Za-z0-9_]*))?)\]$")
MIDDLEWARE = re.compile(r"@middleware\s*\((.*?)\)", re.S)
NAME = re.compile(r"@name\s*\(\s*(['\"])(.+?)\1\s*\)")


class FolioError(RuntimeError):
    pass


@dataclass
class Page:
    uri: str
    view: str
    segments: list[tuple[str, str]]                        # (kind, text): static | param | model | catchall
    bindings: dict[str, tuple[str, str | None]] = field(default_factory=dict)       # parameter -> (model class name, column)
    middleware: list[str] = field(default_factory=list)
    name: str | None = None


class Folio:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.mounts: list[tuple[Path, str, dict[str, list[str]], str]] = []
        self.pages: list[Page] = []

    def route(self, path: str | None = None, uri: str = "/", middleware: dict[str, list[str]] | None = None, namespace: str | None = None) -> "Folio":
        """Treat the Blade views under ``path`` as pages served below ``uri``; ``middleware`` maps a path pattern (``*`` or ``admin/*``) to the middleware its pages get."""
        directory = Path(self.app.resource_path("views", "pages") if path is None else self.app.resolve_path(path))
        self.mounts.append((directory, "/" + uri.strip("/") if uri.strip("/") else "", middleware or {}, namespace or "pages"))
        return self

    # -- discovery -----------------------------------------------------------------------------------------------------------------------------------
    def discover(self) -> list[Page]:
        pages: list[Page] = []
        for directory, prefix, middleware, _ in self.mounts:
            if not directory.is_dir():
                continue
            for file in sorted(directory.rglob(f"*{EXTENSION}")):
                relative = file.relative_to(directory)
                parts = [p for p in str(relative)[: -len(EXTENSION)].split("/")]
                if any(p.startswith(("_", ".")) for p in parts):
                    continue
                if parts[-1] == "index":
                    parts = parts[:-1]
                pages.append(self._page(file, parts, prefix, middleware))
        pages.sort(key=lambda p: [{"static": 0, "param": 1, "model": 1, "catchall": 2}[kind] for kind, _ in p.segments] + [-1])
        return pages

    def _page(self, file: Path, parts: list[str], prefix: str, middleware: dict[str, list[str]]) -> Page:
        segments: list[tuple[str, str]] = []
        bindings: dict[str, tuple[str, str | None]] = {}
        uri = prefix
        for part in parts:
            match = SEGMENT.match(part)
            if match is None:
                if "[" in part or "]" in part:
                    raise FolioError(f"[{part}] is not a valid page segment.")
                segments.append(("static", part))
                uri += f"/{part}"
                continue
            catchall, name, column = bool(match.group(1)), match.group(2), match.group(3)
            if name[0].isupper():
                parameter = Str.snake(name)
                bindings[parameter] = (name, column)
                kind = "model"
            else:
                parameter, kind = name, "param"
            if catchall:
                kind = "catchall"
            segments.append((kind, parameter))
            uri += f"/{{{parameter}}}"
        source = file.read_text(encoding="utf-8")
        relative = "/".join(parts)
        view = f"folio::{prefix}/{relative}"
        self.app.make("view").blade.alias(view, file)
        wanted = [m for pattern, items in middleware.items() if pattern == "*" or re.fullmatch(pattern.replace("*", ".*"), relative) for m in items]
        for found in MIDDLEWARE.findall(source):
            wanted.extend(str(v) for v in re.findall(r"['\"]([^'\"]+)['\"]", found))
        name = NAME.search(source)
        return Page(uri or "/", view, segments, bindings, list(dict.fromkeys(wanted)), name.group(2) if name else None)

    # -- routes ----------------------------------------------------------------------------------------------------------------------------------------
    def register(self) -> list[Page]:
        router = self.app.make("router")
        self.pages = self.discover()
        for page in self.pages:
            route = router.get(page.uri, self._handler(page))
            if any(kind == "catchall" for kind, _ in page.segments):
                route.where(next(text for kind, text in page.segments if kind == "catchall"), ".*")
            if page.middleware:
                route.middleware(*page.middleware)
            if page.name:
                route.name(page.name)
        return self.pages

    def _handler(self, page: Page) -> Any:
        from kitsune.http.exceptions import HttpException
        from kitsune.view import view

        async def serve(request: Any) -> Any:
            data = dict(request.route_params)
            for parameter, (model, column) in page.bindings.items():
                cls = self._model(model)
                value = data.get(parameter)
                found = await (cls.where(column, value).first() if column else cls.find(int(value) if str(value).isdigit() else value))        # (PostgreSQL will not compare text with an integer key)
                if found is None:
                    raise HttpException(404, f"{model} not found.")
                data[parameter] = found
            return view(page.view, data)

        return serve

    def _model(self, name: str) -> Any:
        package = self.app.make("config").get("folio.models", "app.models")
        try:
            module = importlib.import_module(f"{package}.{Str.snake(name)}")
        except ModuleNotFoundError as exc:
            if exc.name and f"{package}.{Str.snake(name)}".startswith(exc.name):
                raise FolioError(f"There is no model [{name}] in [{package}].") from None
            raise
        cls = getattr(module, name, None)
        if cls is None:
            raise FolioError(f"There is no model [{name}] in [{package}.{Str.snake(name)}].")
        return cls


def _commands() -> list[type]:
    from kitsune.console.command import Command

    class FolioList(Command):
        signature = "folio:list"
        description = "List the Folio pages"

        async def handle(self) -> int:
            pages = self.app.make("folio").pages
            if not pages:
                self.line("No Folio pages.")
                return 0
            for page in pages:
                self.line(f"GET  {page.uri:<40} {page.view}" + (f"  [{', '.join(page.middleware)}]" if page.middleware else ""))
            return 0

    return [FolioList]


class FolioServiceProvider(ServiceProvider):
    def register(self) -> None:
        config = self.app.make("config")
        for key, default in (("enabled", True), ("mount", "resources/views/pages"), ("uri", "/"), ("middleware", {}), ("models", "app.models")):
            if not config.has(f"folio.{key}"):
                config.set(f"folio.{key}", default)
        self.app.singleton("folio", lambda c: Folio(c))
        self.app.alias("folio", Folio)
        self.commands(_commands())

    def boot(self) -> None:
        blade = self.app.make("view").blade
        blade.directive("middleware", lambda args: "")
        blade.directive("name", lambda args: "")
        config = self.app.make("config")
        if not config.get("folio.enabled", True):
            return
        folio = self.app.make("folio")
        if not folio.mounts:                                      # an application that mounted its own directories has already said where its pages are
            folio.route(config.get("folio.mount"), config.get("folio.uri"), config.get("folio.middleware"))
        folio.register()


__all__ = ["Folio", "FolioError", "FolioServiceProvider", "Page"]
