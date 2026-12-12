"""Middleware registry: aliases, groups, and turning route middleware entries into pipes."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from kitsune.support.helpers import import_string


class MiddlewareRegistry:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.aliases: dict[str, Any] = {}
        self.groups: dict[str, list[Any]] = {}
        self.global_middleware: list[Any] = []
        self.priority_list: list[Any] = []
        self.disabled: set[Any] = set()
        self.disable_all_route_middleware = False

    # -- configuration (used by ``with_middleware``) --------------------------------------
    def alias(self, mapping: dict[str, Any]) -> "MiddlewareRegistry":
        self.aliases.update(mapping)
        return self

    def append(self, *middleware: Any) -> "MiddlewareRegistry":
        self.global_middleware.extend(middleware)
        return self

    def prepend(self, *middleware: Any) -> "MiddlewareRegistry":
        self.global_middleware[0:0] = middleware
        return self

    def use(self, middleware: list[Any]) -> "MiddlewareRegistry":
        self.global_middleware = list(middleware)
        return self

    def remove(self, *middleware: Any) -> "MiddlewareRegistry":
        self.global_middleware = [m for m in self.global_middleware if m not in middleware]
        return self

    def group(self, name: str, middleware: list[Any]) -> "MiddlewareRegistry":
        self.groups[name] = list(middleware)
        return self

    def append_to_group(self, name: str, *middleware: Any) -> "MiddlewareRegistry":
        self.groups.setdefault(name, []).extend(middleware)
        return self

    def prepend_to_group(self, name: str, *middleware: Any) -> "MiddlewareRegistry":
        self.groups.setdefault(name, [])[0:0] = middleware
        return self

    def web(self, append: list[Any] | None = None, prepend: list[Any] | None = None) -> "MiddlewareRegistry":
        self.groups["web"] = list(prepend or []) + self.groups.get("web", []) + list(append or [])
        return self

    def api(self, append: list[Any] | None = None, prepend: list[Any] | None = None) -> "MiddlewareRegistry":
        self.groups["api"] = list(prepend or []) + self.groups.get("api", []) + list(append or [])
        return self

    def disable(self, *middleware: Any) -> "MiddlewareRegistry":
        """Skip these middleware (aliases, classes or group names); with no arguments, every *route* middleware (tests)."""
        if not middleware:
            self.disable_all_route_middleware = True
        for m in middleware:
            for target, _ in self.expand([m]):
                self.disabled.add(target)
        return self

    def enable_all(self) -> "MiddlewareRegistry":
        self.disabled.clear()
        self.disable_all_route_middleware = False
        return self

    def priority(self, classes: list[Any]) -> "MiddlewareRegistry":
        """Set the order in which these middleware must run relative to each other, wherever they appear on a route."""
        self.priority_list = list(classes)
        return self

    def append_to_priority(self, *classes: Any) -> "MiddlewareRegistry":
        self.priority_list.extend(classes)
        return self

    def prepend_to_priority(self, *classes: Any) -> "MiddlewareRegistry":
        self.priority_list[0:0] = classes
        return self

    def _sort_by_priority(self, expanded: list[tuple[Any, tuple[str, ...]]]) -> list[tuple[Any, tuple[str, ...]]]:
        """Re-order the prioritised middleware among *their own slots*; everything else keeps its place."""
        rank = {id(c): i for i, c in enumerate(self.priority_list)}
        slots = [i for i, (target, _) in enumerate(expanded) if id(target) in rank]
        ordered = sorted((expanded[i] for i in slots), key=lambda e: rank[id(e[0])])
        result = list(expanded)
        for slot, item in zip(slots, ordered):
            result[slot] = item
        return result

    # -- resolution --------------------------------------------------------------------------
    def expand(self, entries: list[Any]) -> list[tuple[Any, tuple[str, ...]]]:
        out: list[tuple[Any, tuple[str, ...]]] = []
        for entry in entries:
            if isinstance(entry, str):
                name, _, rest = entry.partition(":")
                params = tuple(p.strip() for p in rest.split(",")) if rest else ()
                if name in self.groups:
                    out.extend(self.expand(self.groups[name]))
                    continue
                target = self.aliases.get(name)
                if target is None:
                    if "." in name or ":" in entry and "." in name:
                        target = import_string(name)
                    else:
                        raise KeyError(f"Middleware [{name}] is not defined.")
                if isinstance(target, str):
                    target = import_string(target)
                out.append((target, params))
            elif isinstance(entry, (list, tuple)):
                out.extend(self.expand(list(entry)))
            else:
                out.append((entry, ()))
        seen: set[Any] = set()
        unique: list[tuple[Any, tuple[str, ...]]] = []
        for target, params in out:
            key = (id(target), params)
            if key in seen:
                continue
            seen.add(key)
            unique.append((target, params))
        return self._sort_by_priority(unique) if self.priority_list else unique

    def resolve(self, entries: list[Any], route_level: bool = False) -> list[Callable[[Any, Any], Any]]:
        if route_level and self.disable_all_route_middleware:
            return []
        return [self._to_pipe(t, p) for t, p in self.expand(entries) if t not in self.disabled]

    def _to_pipe(self, target: Any, params: tuple[str, ...]) -> Callable[[Any, Any], Any]:
        app = self.app

        async def pipe(request: Any, nxt: Any) -> Any:
            if inspect.isclass(target):
                instance = app.make(target)
                if hasattr(instance, "terminate"):
                    request.state.terminable = [*getattr(request.state, "terminable", []), instance]
                result = instance.handle(request, nxt, *params)
            elif hasattr(target, "handle"):
                result = target.handle(request, nxt, *params)
            else:
                result = target(request, nxt, *params)
            return await result if inspect.isawaitable(result) else result

        return pipe
