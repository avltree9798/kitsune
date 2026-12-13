"""Views, rendered with Jinja2 (Laravel's Blade role): dot names, shared data, composers, helpers."""

from __future__ import annotations

import fnmatch
from typing import Any, Callable

from jinja2 import ChoiceLoader, Environment, FileSystemLoader, TemplateNotFound, select_autoescape
from markupsafe import Markup

from kitsune.http.context import current_request
from kitsune.http.response import HTMLResponse
from kitsune.support.taps import Taps
from kitsune.validation.message_bag import MessageBag

EXTENSIONS = (".html", ".jinja", ".j2", ".txt")


class View:
    def __init__(self, factory: "ViewFactory", name: str, data: dict[str, Any], status: int = 200) -> None:
        self.factory = factory
        self.name = name
        self.data = dict(data)
        self.status = status

    def with_(self, key: str | dict[str, Any], value: Any = None) -> "View":
        if isinstance(key, dict):
            self.data.update(key)
        else:
            self.data[key] = value
        return self

    def render(self) -> str:
        return self.factory.render(self.name, self.data)

    def to_response(self, request: Any = None) -> HTMLResponse:
        return HTMLResponse(self.render(), self.status)

    def __str__(self) -> str:
        return self.render()


class ViewFactory:
    taps = Taps()          # (view name, data): what recording tools such as Telescope listen to

    def __init__(self, app: Any) -> None:
        self.app = app
        self.shared: dict[str, Any] = {}
        self._composers: list[tuple[str, Callable[[View], Any]]] = []
        cfg = app.make("config").get("view", {})
        paths = [app.resolve_path(p) for p in cfg.get("paths", ["resources/views"])]
        self._namespaces: dict[str, Any] = {}
        self._base_loader = ChoiceLoader([FileSystemLoader(p) for p in paths if p])
        self.env = Environment(
            loader=self._base_loader,
            autoescape=select_autoescape(enabled_extensions=("html", "htm", "xml", "jinja", "j2"), disabled_extensions=("txt", "text", "md"),
                                         default=True, default_for_string=True),
            auto_reload=bool(app.make("config").get("app.debug", False)),
        )
        self._install_globals()
        from kitsune.view.blade.engine import BladeEngine

        self.blade = BladeEngine(self, [p for p in paths if p], app.resolve_path(cfg.get("compiled", "storage/framework/views")))

    def add_namespace(self, namespace: str, path: str) -> None:
        """``namespace::view.name`` resolves to ``path``, unless ``resources/views/vendor/<namespace>/`` overrides it."""
        from jinja2 import PrefixLoader

        override = self.app.resource_path("views", "vendor", namespace)
        self._namespaces[namespace] = FileSystemLoader([override, path])
        from pathlib import Path

        self.blade.namespaces[namespace] = [Path(override), Path(path)]
        self.env.loader = ChoiceLoader([self._base_loader, PrefixLoader(self._namespaces, delimiter="::")])

    # -- naming ----------------------------------------------------------------------------
    def _template_name(self, name: str) -> str | None:
        namespace, sep, rest = name.partition("::")
        base = f"{namespace}::{rest.replace('.', '/')}" if sep else name.replace(".", "/")
        for ext in EXTENSIONS:
            try:
                self.env.loader.get_source(self.env, base + ext)  # type: ignore[union-attr]
                return base + ext
            except TemplateNotFound:
                continue
        return None

    def exists(self, name: str) -> bool:
        return self.blade.exists(name) or self._template_name(name) is not None

    def make(self, name: str, data: dict[str, Any] | None = None, status: int = 200) -> View:
        return View(self, name, data or {}, status)

    def share(self, key: str | dict[str, Any], value: Any = None) -> None:
        if isinstance(key, dict):
            self.shared.update(key)
        else:
            self.shared[key] = value

    def composer(self, pattern: str, callback: Callable[[View], Any]) -> None:
        self._composers.append((pattern, callback))

    def render(self, name: str, data: dict[str, Any]) -> str:
        blade = self.blade.exists(name)
        template = None if blade else self._template_name(name)
        if template is None and not blade:
            raise FileNotFoundError(f"View [{name}] not found.")
        view = View(self, name, data)
        for pattern, cb in self._composers:
            if fnmatch.fnmatchcase(name, pattern):
                cb(view)
        context = {**self.shared, **self._request_data(), **view.data}
        output = self.blade.render(name, context) if blade else self.env.get_template(template).render(**context)
        if self.taps:
            self.taps.emit_sync(name, view.data)
        return output

    @staticmethod
    def _request_data() -> dict[str, Any]:
        req = current_request()
        errors = MessageBag()
        if req is not None and req.has_session():
            raw = req.session.get("errors") or {}
            errors = MessageBag(raw.get("default", {}) if isinstance(raw, dict) else {})
        return {"errors": errors, "request": req}

    # -- template globals -------------------------------------------------------------------------------
    def _install_globals(self) -> None:
        from kitsune.vite import ViteProxy

        app = self.app

        def route(name: str, params: dict[str, Any] | None = None, **kw: Any) -> str:
            return app.make("url").route(name, {**(params or {}), **kw})

        def csrf_token() -> str:
            req = current_request()
            return req.session.token() if req is not None and req.has_session() else ""

        def csrf_field() -> Markup:
            return Markup(f'<input type="hidden" name="_token" value="{csrf_token()}">')

        def method_field(method: str) -> Markup:
            return Markup(f'<input type="hidden" name="_method" value="{method.upper()}">')

        def old(key: str | None = None, default: Any = None) -> Any:
            req = current_request()
            return req.old(key, default) if req is not None else default

        def auth_user(name: str | None = None) -> Any:
            req = current_request()
            if req is None:
                return None
            guard = app.make("auth").guard(name)
            return guard.cached_user(req) if hasattr(guard, "cached_user") else None

        self.env.globals.update(
            route=route, url=lambda p="": app.make("url").to(p), asset=lambda p: app.make("url").asset(p),
            csrf_token=csrf_token, csrf_field=csrf_field, method_field=method_field, old=old,
            vite=ViteProxy(app), vite_asset=lambda p, b=None: app.make("vite").asset(p, b), vite_react_refresh=lambda: app.make("vite").react_refresh(),
            vite_content=lambda p, b=None: app.make("vite").content(p, b),
            config=lambda k=None, d=None: app.make("config").get(k, d), auth_user=auth_user,
            session=lambda k=None, d=None: (current_request().session.get(k, d) if current_request() and current_request().has_session() else d),
            __=lambda k, r=None, l=None: app.make("translator").get(k, r, l), trans=lambda k, r=None, l=None: app.make("translator").get(k, r, l),
            trans_choice=lambda k, n, r=None, l=None: app.make("translator").choice(k, n, r, l),
            app_name=app.make("config").get("app.name", "Kitsune"),
        )


def view(name: str, data: dict[str, Any] | None = None, status: int = 200) -> View:
    from kitsune.foundation.application import Application

    return Application.get_instance().make("view").make(name, data, status)
