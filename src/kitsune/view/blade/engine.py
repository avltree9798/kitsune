"""The Blade engine: finds ``*.blade.html`` views, compiles them (cached in memory and in ``storage/framework/views``), renders them, and holds the extension points
(``directive``, ``if_``, ``component``...)."""

from __future__ import annotations

import hashlib
import linecache
import traceback
from pathlib import Path
from typing import Any, Callable

from kitsune.view.blade.compiler import COMPILER_VERSION, BladeCompiler, Compiled
from kitsune.view.blade.errors import BladeError, BladeRenderError
from kitsune.view.blade.runtime import AttributeBag, Runtime

EXTENSION = ".blade.html"


class BladeEngine:
    def __init__(self, factory: Any, paths: list[str], cache_path: str | None = None) -> None:
        self.factory, self.app = factory, factory.app
        self.paths = [Path(p) for p in paths if p]
        self.namespaces: dict[str, list[Path]] = {}
        self.cache_path = Path(cache_path) if cache_path else None
        self.custom_directives: dict[str, Callable[..., str]] = {}
        self.custom_ifs: dict[str, Callable[..., Any]] = {}
        self._compiled: dict[str, tuple[int, Any, Compiled]] = {}
        self._helpers: dict[str, Any] | None = None
        self.component_stack: list[dict[str, Any]] = []
        self.components: dict[str, Any] = {}                      # alias -> class or view name
        self.aliases: dict[str, Path] = {}                         # view name -> file, for views whose names cannot be spelled as dotted paths (Folio pages)
        self.component_namespaces: dict[str, str] = {}            # prefix -> python package holding component classes
        self.depth = 0

    # -- extension points ---------------------------------------------------------------------------------------------------------------------------
    def directive(self, name: str, handler: Callable[[str | None], str]) -> None:
        """``handler(arguments)`` returns the Python statements the directive stands for (a string, may be several lines)."""
        self.custom_directives[name] = handler
        self._compiled.clear()

    def if_(self, name: str, condition: Callable[..., Any]) -> None:
        """``Blade.if_("disk", lambda name: ...)`` gives templates ``@disk('x') ... @elsedisk('y') ... @else ... @enddisk``."""
        self.custom_ifs[name] = condition
        self._compiled.clear()

    def component(self, alias: str, target: Any) -> None:
        """``Blade.component("alert", Alert)`` registers a class; ``Blade.component("panel", "layouts.panel")`` an anonymous component stored under a view name."""
        self.components[alias] = target

    def component_namespace(self, prefix: str, package: str) -> None:
        """``<x-pkg::alert>`` resolves to the class ``Alert`` in ``package.alert``, or the anonymous view ``pkg::components.alert``."""
        self.component_namespaces[prefix] = package

    def helpers(self) -> dict[str, Any]:
        if self._helpers is None:
            self._helpers = {**self.factory.env.globals, "e": Runtime.e}
        return self._helpers

    # -- finding ----------------------------------------------------------------------------------------------------------------------------------------
    def alias(self, name: str, path: Path) -> None:
        self.aliases[name] = Path(path)

    def find(self, name: str) -> Path | None:
        if name in self.aliases:
            return self.aliases[name]
        namespace, sep, rest = name.partition("::")
        relative = rest.replace(".", "/") + EXTENSION if sep else name.replace(".", "/") + EXTENSION
        roots = self.namespaces.get(namespace, []) if sep else self.paths
        for root in roots:
            candidate = root / relative
            if candidate.is_file():
                return candidate
        return None

    def exists(self, name: str) -> bool:
        return self.find(name) is not None

    # -- compiling --------------------------------------------------------------------------------------------------------------------------------------
    def compile(self, path: Path, name: str) -> tuple[Any, Compiled]:
        stat = path.stat()
        key = str(path)
        cached = self._compiled.get(key)
        if cached is not None and cached[0] == stat.st_mtime_ns:
            return cached[1], cached[2]
        source = path.read_text(encoding="utf-8")
        compiler = BladeCompiler(self.custom_directives, set(self.custom_ifs))
        compiler.engine = self
        digest = hashlib.sha256(f"{COMPILER_VERSION}\0{sorted(self.custom_directives)}\0{sorted(self.custom_ifs)}\0{source}".encode()).hexdigest()
        compiled = self._read_disk(digest)
        if compiled is None:
            compiled = compiler.compile(source, name)
            self._write_disk(digest, compiled)
        filename = f"<blade {name}>"
        code = compile(compiled.source, filename, "exec")
        namespace: dict[str, Any] = {}
        exec(code, namespace)
        linecache.cache[filename] = (len(compiled.source), None, compiled.source.splitlines(True), filename)
        function = namespace["__render"]
        self._compiled[key] = (stat.st_mtime_ns, function, compiled)
        return function, compiled

    def _read_disk(self, digest: str) -> Compiled | None:
        if self.cache_path is None:
            return None
        file = self.cache_path / f"{digest}.json"
        if not file.is_file():
            return None
        import json

        data = json.loads(file.read_text())
        return Compiled(data["name"], data["source"], {int(k): v for k, v in data["lines"].items()}, [tuple(p) for p in data["props"]], [tuple(p) for p in data["aware"]])

    def _write_disk(self, digest: str, compiled: Compiled) -> None:
        if self.cache_path is None:
            return
        import json

        self.cache_path.mkdir(parents=True, exist_ok=True)
        (self.cache_path / f"{digest}.json").write_text(json.dumps({"name": compiled.name, "source": compiled.source, "lines": compiled.lines, "props": compiled.props,
                                                                    "aware": compiled.aware}))

    def clear_compiled(self) -> int:
        self._compiled.clear()
        removed = 0
        if self.cache_path is not None and self.cache_path.is_dir():
            for file in self.cache_path.glob("*.json"):
                file.unlink()
                removed += 1
        return removed

    def compile_all(self) -> int:
        count = 0
        roots = [(None, p) for p in self.paths] + [(ns, p) for ns, ps in self.namespaces.items() for p in ps]
        for namespace, root in roots:
            for file in sorted(root.rglob(f"*{EXTENSION}")):
                relative = str(file.relative_to(root))[: -len(EXTENSION)].replace("/", ".")
                self.compile(file, f"{namespace}::{relative}" if namespace else relative)
                count += 1
        return count

    # -- rendering -----------------------------------------------------------------------------------------------------------------------------------
    def render(self, name: str, data: dict[str, Any]) -> str:
        return self._render(name, data, None)

    def render_string(self, source: str, data: dict[str, Any], shared: Runtime | None = None) -> str:
        """Render Blade source that is not in a file (what a class component's ``render()`` may return)."""
        compiled = BladeCompiler(self.custom_directives, set(self.custom_ifs)).compile(source, "inline")
        namespace: dict[str, Any] = {}
        exec(compile(compiled.source, "<blade inline>", "exec"), namespace)
        runtime = Runtime(self, "inline", data, shared)
        return namespace["__render"](runtime, data, runtime.lookup)

    def render_nested(self, name: str, data: dict[str, Any], parent: Runtime) -> str:
        if self.exists(name):
            return self._render(name, data, parent)
        return self.factory.render(name, data)                    # a plain Jinja view

    def _render(self, name: str, data: dict[str, Any], shared: Runtime | None, attributes: dict[str, Any] | None = None) -> str:
        path = self.find(name)
        if path is None:
            raise FileNotFoundError(f"View [{name}] not found.")
        runtime = Runtime(self, name, data, shared)
        runtime.component_attributes = attributes or {}
        try:
            return self._render_runtime(path, name, runtime)
        finally:
            if runtime.pushed_props:
                self.component_stack.pop()

    def _render_runtime(self, path: Path, name: str, runtime: Runtime) -> str:
        output = self.run(path, name, runtime)
        guard = 0
        while runtime.layout is not None:                         # the child's own output comes first, then the layout it extends (as in Laravel)
            layout, runtime.layout = runtime.layout, None
            guard += 1
            if guard > 25:
                raise BladeError("Layouts extend each other too deeply.")
            parent_path = self.find(layout)
            if parent_path is None:
                raise FileNotFoundError(f"Layout [{layout}] not found.")
            output += self.run(parent_path, layout, runtime)
        return output

    def run(self, path: Path, name: str, runtime: Runtime) -> str:
        function, compiled = self.compile(path, name)
        self.depth += 1
        try:
            return function(runtime, runtime.data, runtime.lookup)
        except BladeError:
            raise
        except Exception as exc:
            line = self._template_line(exc, name, compiled)
            raise BladeRenderError(f"{type(exc).__name__}: {exc}", name, line) from exc
        finally:
            self.depth -= 1

    @staticmethod
    def _template_line(exc: BaseException, name: str, compiled: Compiled) -> int:
        return next((compiled.lines.get(frame.lineno or 0, 0) for frame in reversed(traceback.extract_tb(exc.__traceback__)) if frame.filename == f"<blade {name}>"), 0)

    # -- components ---------------------------------------------------------------------------------------------------------------------------------
    def resolve_component(self, name: str) -> tuple[str, Any]:
        """``("class", cls)`` or ``("view", name)`` for the ``<x-name>`` of a template."""
        if name in self.components:
            target = self.components[name]
            return ("class", target) if isinstance(target, type) else ("view", target)
        prefix, sep, rest = name.partition("::")
        if sep and prefix in self.component_namespaces:
            cls = self._import_component(self.component_namespaces[prefix], rest)
            if cls is not None:
                return "class", cls
        base = f"{prefix}::components.{rest}" if sep else f"components.{name}"
        if not self.exists(base) and "-" in base:
            base = base.replace("-", "_") if self.exists(base.replace("-", "_")) or self.exists(base.replace("-", "_") + ".index") else base
        if not sep:
            cls = self._import_component(self.app.make("config").get("view.component_namespace", "app.view.components"), name)
            if cls is not None:
                return "class", cls
        for candidate in (base, f"{base}.index", f"{base}.{base.rsplit('.', 1)[-1]}"):
            if self.exists(candidate):
                return "view", candidate
        raise FileNotFoundError(f"Unable to find a component for <x-{name}>.")

    @staticmethod
    def _import_component(package: str, name: str) -> type | None:
        import importlib

        from kitsune.support.str import Str

        parts = [Str.snake(p.replace("-", "_")) for p in name.split(".")]
        module = f"{package}.{'.'.join(parts)}"
        try:
            imported = importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name and module.startswith(exc.name) and (exc.name == module or module.startswith(exc.name + ".")):
                return None
            raise
        return getattr(imported, Str.studly(parts[-1]), None)

    def render_component(self, name: str, attributes: dict[str, Any], slot: Any, slots: dict[str, Any], parent: Runtime) -> str:
        if name == "dynamic-component":
            attributes = dict(attributes)
            name = str(attributes.pop("component"))
        kind, target = self.resolve_component(name)
        named = {k.replace("-", "_"): v for k, v in slots.items()}
        if kind == "view":
            data = {**named, "slot": slot, "attributes": AttributeBag(attributes)}
            return self.render_nested_component(target, data, parent, attributes)
        return self._render_class_component(target, attributes, slot, named, parent)

    def render_nested_component(self, view: str, data: dict[str, Any], parent: Runtime, attributes: dict[str, Any]) -> str:
        if self.exists(view):
            return self._render(view, data, parent, attributes)
        return self.factory.render(view, data)

    def _render_class_component(self, cls: type, attributes: dict[str, Any], slot: Any, named: dict[str, Any], parent: Runtime) -> str:
        import inspect

        parameters = [p for p in inspect.signature(cls.__init__).parameters.values() if p.name != "self" and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
        accepted = {p.name for p in parameters}
        arguments: dict[str, Any] = {}
        rest = dict(attributes)
        for key in list(rest):
            snake = key.replace("-", "_")
            if snake in accepted:
                arguments[snake] = rest.pop(key)
        instance = cls(**arguments)
        if hasattr(instance, "should_render") and not instance.should_render():
            return ""
        data: dict[str, Any] = {k: v for k, v in vars(instance).items() if not k.startswith("_")}
        for attribute in dir(instance):
            if not attribute.startswith("_") and attribute not in data and attribute not in ("render", "data", "should_render") and callable(getattr(instance, attribute)):
                data[attribute] = getattr(instance, attribute)
        if hasattr(instance, "data"):
            data.update(instance.data())
        data.update({**named, "slot": slot, "attributes": AttributeBag(rest)})
        rendered = instance.render() if hasattr(instance, "render") else None
        if callable(rendered):
            return str(rendered(data))
        if rendered is None:
            raise FileNotFoundError(f"{cls.__name__} has no render() method.")
        if isinstance(rendered, str) and not hasattr(rendered, "__html__") and self.factory.exists(rendered):
            return self.render_nested_component(rendered, data, parent, rest)
        return self.render_string(str(rendered), data, parent)

