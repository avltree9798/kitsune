"""Volt: a component in one file. The Python between ``@volt`` and ``@endvolt`` is its state and behaviour; everything after ``@endvolt`` is its Blade template.

    @volt
    state(count=0)

    def increment(this, by=1):
        this.count += by
    @endvolt
    <div><button wire:click="increment">{{ count }}</button></div>

The class form works too: define a ``Component`` subclass in the block and the template becomes its ``render()``.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any, Callable

from kitsune.livewire.component import Component, computed, on
from kitsune.support.str import Str

BLOCK = re.compile(r"\A\s*@volt\b(.*?)@endvolt", re.S)


class VoltError(RuntimeError):
    pass


class Definition:
    """What the Python block describes, collected by the helper functions it calls."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = {}
        self.mount: Callable[..., Any] | None = None
        self.rules: dict[str, Any] = {}
        self.locked: list[str] = []
        self.listeners: dict[str, str] = {}
        self.lazy = False


def _method(function: Callable[..., Any]) -> Callable[..., Any]:
    """An action: functions whose first parameter is ``this`` get the component there; others are called with just their arguments."""
    names = list(inspect.signature(function).parameters)
    takes_this = bool(names) and names[0] in ("this", "self")
    if inspect.iscoroutinefunction(function):
        async def awaited(self: Any, *args: Any, **kwargs: Any) -> Any:
            return await (function(self, *args, **kwargs) if takes_this else function(*args, **kwargs))

        wrapper: Callable[..., Any] = awaited
    else:
        def plain(self: Any, *args: Any, **kwargs: Any) -> Any:
            return function(self, *args, **kwargs) if takes_this else function(*args, **kwargs)

        wrapper = plain
    wrapper.__name__ = function.__name__
    for attribute in ("_livewire_computed", "_livewire_events"):
        if hasattr(function, attribute):
            setattr(wrapper, attribute, getattr(function, attribute))
    return wrapper


def build_component(name: str, code: str, template: str, filename: str) -> type[Component]:
    definition = Definition()

    def state(**defaults: Any) -> None:
        definition.state.update(defaults)

    def mount(function: Callable[..., Any]) -> Callable[..., Any]:
        definition.mount = function
        return function

    def rules(**checks: Any) -> None:
        definition.rules.update(checks)

    def lock(*names: str) -> None:
        definition.locked.extend(names)

    def listen(**listeners: str) -> None:
        definition.listeners.update(listeners)

    def lazy(value: bool = True) -> None:
        definition.lazy = value

    namespace: dict[str, Any] = {"Component": Component, "state": state, "mount": mount, "rules": rules, "locked": lock, "listeners": listen, "lazy": lazy, "computed": computed, "on": on,
                                 "__name__": f"volt.{name}"}
    try:
        exec(compile(code, filename, "exec"), namespace)
    except SyntaxError as exc:
        raise VoltError(f"The Python in [{name}] is invalid: {exc.msg} (line {exc.lineno})") from None
    classes = [v for v in namespace.values() if inspect.isclass(v) and issubclass(v, Component) and v is not Component and v.__module__ == namespace["__name__"]]
    if classes:
        cls = classes[0]
        if "render" not in vars(cls):
            cls.render = lambda self, _template=template: _template                      # type: ignore[assignment]
        return cls
    attributes: dict[str, Any] = {"render": lambda self: template, "__module__": namespace["__name__"], "locked": list(definition.locked), "listeners": dict(definition.listeners),
                                  "lazy": definition.lazy, "rules": dict(definition.rules), "__annotations__": {}}
    for key, value in definition.state.items():
        attributes[key] = value
        attributes["__annotations__"][key] = type(value) if value is not None else Any
    reserved = {"Component", "state", "mount", "rules", "locked", "listeners", "lazy", "computed", "on"}
    for key, value in namespace.items():
        if key.startswith("_") or key in reserved or not inspect.isfunction(value) or value.__module__ != namespace["__name__"]:
            continue
        attributes[key] = _method(value)
    if definition.mount is not None:
        attributes["mount"] = _method(definition.mount)
    return type(Str.studly(name.replace("-", "_").replace(".", "_")), (Component,), attributes)


class Volt:
    """Finds Volt components in the view directories (``volt.mount`` in the config, default ``resources/views/livewire``) and serves them as pages."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._cache: dict[str, tuple[int, type[Component]]] = {}

    def paths(self) -> list[Path]:
        configured = self.app.make("config").get("volt.mount", ["resources/views/livewire"])
        return [Path(self.app.resolve_path(p)) for p in configured]

    def find(self, name: str) -> Path | None:
        relative = name.replace(".", "/") + ".blade.html"
        for root in self.paths():
            candidate = root / relative
            if candidate.is_file() and BLOCK.match(candidate.read_text(encoding="utf-8")):
                return candidate
        return None

    def component(self, name: str) -> type[Component] | None:
        path = self.find(name)
        if path is None:
            return None
        stamp = path.stat().st_mtime_ns
        cached = self._cache.get(str(path))
        if cached is not None and cached[0] == stamp:
            return cached[1]
        source = path.read_text(encoding="utf-8")
        match = BLOCK.match(source)
        assert match is not None
        cls = build_component(name, match.group(1).strip("\n"), source[match.end():].lstrip("\n"), str(path))
        self._cache[str(path)] = (stamp, cls)
        return cls

    def route(self, uri: str, name: str, layout: str | None = None) -> Any:
        """``Volt.route("/counter", "counter")``: a page that is just this component (inside ``layout``'s ``{{ slot }}`` when given)."""
        from kitsune.http.response import HTMLResponse
        from kitsune.livewire.manager import _PENDING

        async def page(request: Any) -> Any:
            manager = self.app.make("livewire")
            _PENDING.set({})
            body = await manager.mount(name, {k: v for k, v in request.route_params.items()})
            if layout is not None:
                from markupsafe import Markup

                text = self.app.make("view").render(layout, {"slot": Markup(body)})
            else:
                scripts = self.app.make("view").blade.render_string("@livewireStyles@livewireScripts", {})
                text = f"<!doctype html><html><head><meta charset=\"utf-8\"></head><body>{body}{scripts}</body></html>"
            return HTMLResponse(await manager.finish_page(text))

        return self.app.make("router").get(uri, page).middleware(*self.app.make("config").get("livewire.middleware", ["web"]))
