"""The service container: bindings, singletons, aliases and constructor auto-wiring."""

from __future__ import annotations

import inspect
import typing
from typing import Any, Callable

# Types that are never resolved from the container by annotation. ``typing.Any`` is a class on 3.11+.
_SCALARS = (str, int, float, bool, bytes, list, dict, tuple, set, type(None), object, typing.Any)


class BindingResolutionError(Exception):
    pass


def type_hints(fn: Callable[..., Any]) -> dict[str, Any]:
    """Best-effort resolved annotations (tolerates unresolvable forward references)."""
    try:
        return typing.get_type_hints(fn)
    except Exception:
        out: dict[str, Any] = {}
        for name, p in inspect.signature(fn).parameters.items():
            out[name] = p.annotation
        return out


def unwrap_optional(annotation: Any) -> Any:
    origin = typing.get_origin(annotation)
    if origin is typing.Union or (origin is not None and getattr(origin, "__name__", "") == "UnionType"):
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


class Container:
    def __init__(self) -> None:
        self._bindings: dict[Any, tuple[Callable[..., Any], bool]] = {}
        self._instances: dict[Any, Any] = {}
        self._aliases: dict[Any, Any] = {}
        self._extenders: dict[Any, list[Callable[[Any, "Container"], Any]]] = {}
        self._resolving: dict[Any, list[Callable[[Any, "Container"], Any]]] = {}

    # -- registration ----------------------------------------------------
    def bind(self, abstract: Any, concrete: Callable[..., Any] | Any | None = None, shared: bool = False) -> None:
        """Bind ``abstract``. ``concrete`` may be a class (auto-built), a factory function
        ``(container) -> instance`` or a literal value (returned as-is)."""
        self._instances.pop(abstract, None)
        if concrete is None:
            concrete = abstract
        if isinstance(concrete, type):
            factory: Callable[..., Any] = lambda c, _cls=concrete, **kw: c.build(_cls, kw)  # noqa: E731
        elif inspect.isroutine(concrete):
            factory = concrete
        else:
            factory = lambda c, _v=concrete: _v  # noqa: E731
        self._bindings[abstract] = (factory, shared)

    def singleton(self, abstract: Any, concrete: Callable[..., Any] | Any | None = None) -> None:
        self.bind(abstract, concrete, shared=True)

    def bind_if(self, abstract: Any, concrete: Any = None, shared: bool = False) -> None:
        if not self.bound(abstract):
            self.bind(abstract, concrete, shared)

    def instance(self, abstract: Any, instance: Any) -> Any:
        self._instances[abstract] = instance
        return instance

    def alias(self, abstract: Any, alias: Any) -> None:
        self._aliases[alias] = abstract

    def extend(self, abstract: Any, callback: Callable[[Any, "Container"], Any]) -> None:
        abstract = self._resolve_alias(abstract)
        if abstract in self._instances:
            self._instances[abstract] = callback(self._instances[abstract], self)
        else:
            self._extenders.setdefault(abstract, []).append(callback)

    def resolving(self, abstract: Any, callback: Callable[[Any, "Container"], Any]) -> None:
        self._resolving.setdefault(self._resolve_alias(abstract), []).append(callback)

    def forget_instance(self, abstract: Any) -> None:
        self._instances.pop(self._resolve_alias(abstract), None)

    # -- introspection ----------------------------------------------------
    def _resolve_alias(self, abstract: Any) -> Any:
        seen = 0
        while abstract in self._aliases and seen < 20:
            abstract = self._aliases[abstract]
            seen += 1
        return abstract

    def bound(self, abstract: Any) -> bool:
        abstract = self._resolve_alias(abstract)
        return abstract in self._bindings or abstract in self._instances

    has = bound

    # -- resolution --------------------------------------------------------
    def make(self, abstract: Any, **params: Any) -> Any:
        abstract = self._resolve_alias(abstract)
        if abstract in self._instances and not params:
            return self._instances[abstract]

        if abstract in self._bindings:
            concrete, shared = self._bindings[abstract]
            obj = concrete(self, **params) if params else concrete(self)
        elif isinstance(abstract, type):
            obj, shared = self.build(abstract, params), False
        else:
            raise BindingResolutionError(f"Target [{abstract}] is not bound in the container.")

        for ext in self._extenders.get(abstract, []):
            obj = ext(obj, self)
        if shared and not params:
            self._instances[abstract] = obj
        for cb in self._resolving.get(abstract, []):
            cb(obj, self)
        return obj

    def build(self, cls: type, params: dict[str, Any] | None = None) -> Any:
        if not inspect.isclass(cls):
            raise BindingResolutionError(f"Cannot build non-class [{cls!r}].")
        if inspect.isabstract(cls):
            raise BindingResolutionError(f"Target [{cls.__name__}] is abstract and not bound.")
        init = cls.__init__
        if init is object.__init__:
            return cls()
        args = self._dependencies(init, params or {}, skip=1, owner=cls)
        return cls(**args)

    def call(self, fn: Callable[..., Any], params: dict[str, Any] | None = None) -> Any:
        """Call ``fn`` resolving its arguments from ``params`` then the container. May return an awaitable."""
        args = self._dependencies(fn, params or {}, skip=0, owner=getattr(fn, "__qualname__", fn))
        return fn(**args)

    def _dependencies(self, fn: Callable[..., Any], params: dict[str, Any], skip: int, owner: Any) -> dict[str, Any]:
        sig = inspect.signature(fn)
        hints = type_hints(fn)
        out: dict[str, Any] = {}
        for i, (name, p) in enumerate(sig.parameters.items()):
            if i < skip or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                continue
            if name in params:
                out[name] = params[name]
                continue
            ann = unwrap_optional(hints.get(name, p.annotation))
            if inspect.isclass(ann) and ann is not inspect.Parameter.empty and ann not in _SCALARS and self._can_make(ann):
                try:
                    out[name] = self.make(ann)
                    continue
                except BindingResolutionError:
                    if p.default is p.empty:
                        raise
            elif ann is not inspect.Parameter.empty and not inspect.isclass(ann) and self.bound(ann):
                out[name] = self.make(ann)
                continue
            if p.default is not p.empty:
                continue
            if self.bound(name):
                out[name] = self.make(name)
                continue
            raise BindingResolutionError(f"Unresolvable dependency [{name}] in [{owner}]")
        return out

    def _can_make(self, cls: type) -> bool:
        return self.bound(cls) or (inspect.isclass(cls) and not inspect.isabstract(cls))

    def __getitem__(self, key: Any) -> Any:
        return self.make(key)

    def __contains__(self, key: Any) -> bool:
        return self.bound(key)
