"""What a compiled template talks to while it renders: escaping, the ``loop`` object, sections and stacks, includes, authorisation, attribute bags."""

from __future__ import annotations

import builtins
import html
import inspect
import json
import re
from typing import Any, Callable, Iterable

from markupsafe import Markup

from kitsune.view.blade.errors import BladeError, UndefinedVariable

PARENT = "@@parent-placeholder@@"


class Undefined:
    """A variable the view was not given: falsy, and any attempt to show or use it says which one it was."""

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)

    def _fail(self, *_: Any, **__: Any) -> Any:
        raise UndefinedVariable(f"Undefined variable [{self._name}]")

    __str__ = __html__ = __iter__ = __call__ = __getattr__ = __getitem__ = __len__ = __int__ = __float__ = __add__ = __radd__ = _fail

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"<undefined {self._name}>"


def is_undefined(value: Any) -> bool:
    return isinstance(value, Undefined)


class Loop:
    """Blade's ``$loop``: where we are in a ``@foreach``."""

    def __init__(self, count: int, depth: int, parent: "Loop | None") -> None:
        self.count, self.depth, self.parent = count, depth, parent
        self.index = -1

    @property
    def iteration(self) -> int:
        return self.index + 1

    @property
    def remaining(self) -> int:
        return self.count - self.iteration

    @property
    def first(self) -> bool:
        return self.index == 0

    @property
    def last(self) -> bool:
        return self.iteration == self.count

    @property
    def even(self) -> bool:
        return self.iteration % 2 == 0

    @property
    def odd(self) -> bool:
        return self.iteration % 2 == 1


class LoopIterator:
    def __init__(self, iterable: Any, parent: "LoopIterator | None", pairs: bool) -> None:
        if isinstance(iterable, dict):
            items = list(iterable.items()) if pairs else list(iterable.values())
        elif pairs:
            items = list(enumerate(iterable))
        else:
            items = list(iterable) if iterable is not None and not is_undefined(iterable) else []
        self.items = items
        self.loop = Loop(len(items), parent.loop.depth + 1 if parent else 1, parent.loop if parent else None)

    @property
    def empty(self) -> bool:
        return not self.items

    def __iter__(self) -> Any:
        for item in self.items:
            self.loop.index += 1
            yield item


class AttributeBag:
    """A component's extra attributes: ``{{ attributes }}`` prints them, ``attributes.merge({...})`` combines them with defaults (``class`` values are joined)."""

    def __init__(self, attributes: dict[str, Any] | None = None) -> None:
        self.attributes: dict[str, Any] = dict(attributes or {})

    def get(self, key: str, default: Any = None) -> Any:
        return self.attributes.get(key, default)

    def has(self, *keys: str) -> bool:
        return all(k in self.attributes for k in keys)

    def has_any(self, *keys: str) -> bool:
        return any(k in self.attributes for k in keys)

    def missing(self, key: str) -> bool:
        return key not in self.attributes

    def only(self, *keys: str) -> "AttributeBag":
        wanted = [k for g in keys for k in ([g] if isinstance(g, str) else g)]
        return AttributeBag({k: v for k, v in self.attributes.items() if k in wanted})

    def except_(self, *keys: str) -> "AttributeBag":
        unwanted = [k for g in keys for k in ([g] if isinstance(g, str) else g)]
        return AttributeBag({k: v for k, v in self.attributes.items() if k not in unwanted})

    def where_starts_with(self, *prefixes: str) -> "AttributeBag":
        return AttributeBag({k: v for k, v in self.attributes.items() if k.startswith(prefixes)})

    def where_does_not_start_with(self, *prefixes: str) -> "AttributeBag":
        return AttributeBag({k: v for k, v in self.attributes.items() if not k.startswith(prefixes)})

    def filter(self, callback: Callable[[Any, str], bool]) -> "AttributeBag":
        return AttributeBag({k: v for k, v in self.attributes.items() if callback(v, k)})

    def merge(self, defaults: dict[str, Any] | None = None, escape: bool = True) -> "AttributeBag":
        merged = dict(defaults or {})
        for key, value in self.attributes.items():
            if key in ("class", "style") and key in merged:
                joiner = " " if key == "class" else ";"
                merged[key] = joiner.join(str(p).strip() for p in (merged[key], value) if str(p).strip())
            else:
                merged[key] = value
        return AttributeBag(merged)

    def class_(self, *classes: Any) -> "AttributeBag":
        return self.merge({"class": class_names(list(classes))})

    prepends = merge

    def is_empty(self) -> bool:
        return not self.attributes

    def is_not_empty(self) -> bool:
        return bool(self.attributes)

    def __bool__(self) -> bool:
        return bool(self.attributes)

    def __getitem__(self, key: str) -> Any:
        return self.attributes[key]

    def __iter__(self) -> Any:
        return iter(self.attributes.items())

    def __html__(self) -> str:
        parts = []
        for key, value in self.attributes.items():
            if value is False or value is None:
                continue
            parts.append(html.escape(key) if value is True else f'{html.escape(key)}="{html.escape(str(value), quote=True)}"')
        return " ".join(parts)

    __str__ = __html__


def class_names(value: Any) -> str:
    """``["a", {"b": cond}, "c"]`` -> ``"a b c"``: strings are kept, dict entries only when their value is truthy."""
    out: list[str] = []
    for item in value if isinstance(value, (list, tuple)) else [value]:
        if isinstance(item, dict):
            out.extend(str(k) for k, v in item.items() if v)
        elif item:
            out.extend(c for c in str(item).split() if c)
    return " ".join(dict.fromkeys(out))


def run_sync(awaitable: Any) -> Any:
    """Drive a coroutine that never actually waits (a policy that only compares values) to its result, from synchronous code."""
    if not inspect.iscoroutine(awaitable):
        return awaitable
    try:
        awaitable.send(None)
    except StopIteration as done:
        return done.value
    awaitable.close()
    raise BladeError("This check waits for I/O; do it in the controller and pass the result to the view.")


class Runtime:
    """One render: its data, sections, stacks, and the layout (if any) it extends."""

    PARENT = PARENT

    def __init__(self, engine: Any, name: str, data: dict[str, Any], shared: "Runtime | None" = None) -> None:
        self.engine, self.name, self.data = engine, name, data
        self.layout: str | None = None
        if shared is not None:                                 # an @include shares nothing but the once-markers and the stacks with its parent
            self.sections, self.stacks, self.prepends, self.onces = shared.sections, shared.stacks, shared.prepends, shared.onces
        else:
            self.sections: dict[str, str] = {}
            self.stacks: dict[str, list[str]] = {}
            self.prepends: dict[str, list[str]] = {}
            self.onces: set[str] = set()
        self.component_attributes: dict[str, Any] = {}
        self.props_resolved: dict[str, Any] = {}
        self.pushed_props = False
        self.aware_defaults: dict[str, Any] = {}

    # -- names -------------------------------------------------------------------------------------------------------------------------------------
    def lookup(self, name: str) -> Any:
        if name in self.data:
            return self.data[name]
        helpers = self.engine.helpers()
        if name in helpers:
            return helpers[name]
        return getattr(builtins, name) if hasattr(builtins, name) else Undefined(name)

    def helper(self, name: str) -> Any:
        return self.engine.helpers()[name]

    # -- output -------------------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def s(value: Any) -> str:
        """To text without escaping: ``None`` is nothing."""
        if value is None:
            return ""
        if hasattr(value, "__html__"):
            return str(value.__html__())
        return str(value)

    @staticmethod
    def e(value: Any) -> str:
        """To text, escaped, unless it already is markup."""
        if value is None:
            return ""
        if hasattr(value, "__html__"):
            return str(value.__html__())
        return html.escape(str(value), quote=True)

    def json(self, value: Any, *_: Any) -> Markup:
        text = json.dumps(value, default=self._json_default, ensure_ascii=False, separators=(",", ":"))
        return Markup(text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))

    @staticmethod
    def _json_default(value: Any) -> Any:
        if hasattr(value, "to_dict"):
            return value.to_dict()
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)

    @staticmethod
    def class_attribute(value: Any) -> Markup:
        names = class_names(value)
        return Markup(f'class="{html.escape(names, quote=True)}"') if names else Markup("")

    @staticmethod
    def style_attribute(value: Any) -> Markup:
        parts: list[str] = []
        for item in value if isinstance(value, (list, tuple)) else [value]:
            if isinstance(item, dict):
                parts.extend(str(k).rstrip(";") for k, v in item.items() if v)
            elif item:
                parts.append(str(item).rstrip(";"))
        return Markup(f'style="{html.escape("; ".join(parts) + ";", quote=True)}"') if parts else Markup("")

    @staticmethod
    def dump(*values: Any) -> Markup:
        return Markup("<pre>" + html.escape("\n".join(repr(v) for v in values)) + "</pre>")

    @staticmethod
    def dd(*values: Any) -> None:
        raise BladeError("dd(): " + "; ".join(repr(v) for v in values))

    # -- conditions ---------------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def isset(evaluate: Callable[[], Any]) -> bool:
        try:
            value = evaluate()
        except (AttributeError, KeyError, IndexError, TypeError, UndefinedVariable):
            return False
        return value is not None and not is_undefined(value)

    @staticmethod
    def empty(evaluate: Callable[[], Any]) -> bool:
        try:
            value = evaluate()
        except (AttributeError, KeyError, IndexError, TypeError, UndefinedVariable):
            return True
        return not value

    def loop(self, iterable: Any, parent: LoopIterator | None, pairs: bool) -> LoopIterator:
        return LoopIterator(iterable, parent, pairs)

    def error(self, field: str, bag: str = "default") -> str | None:
        errors = self.data.get("errors")
        if errors is None or not hasattr(errors, "first"):
            return None
        return errors.first(field) or None

    def session(self, key: str) -> Any:
        return self.helper("session")(key)

    def environment(self, *names: Any) -> bool:
        flat = [n for g in names for n in ([g] if isinstance(g, str) else g)]
        return self.engine.app.environment(*flat) is True

    def auth_check(self, guard: str | None = None) -> bool:
        return self.helper("auth_user")(guard) is not None

    def can(self, ability: str, *arguments: Any) -> bool:
        return bool(run_sync(self.engine.app.make("gate").allows(ability, *arguments)))

    def canany(self, abilities: list[str], *arguments: Any) -> bool:
        return bool(run_sync(self.engine.app.make("gate").any(list(abilities), *arguments)))

    def custom_if(self, name: str, arguments: tuple[Any, ...]) -> bool:
        return bool(self.engine.custom_ifs[name](*arguments))

    def inject(self, service: Any) -> Any:
        from kitsune.support.helpers import import_string

        return self.engine.app.make(import_string(service) if isinstance(service, str) and "." in service else service)

    # -- layouts and sections ---------------------------------------------------------------------------------------------------------------------
    def extend(self, layout: str) -> None:
        self.layout = layout

    def end_section(self, name: str, content: str, mode: str) -> None:
        if mode == "overwrite":
            self.sections[name] = content
        elif mode == "append":
            self.sections[name] = self.sections.get(name, "") + content
        elif name in self.sections:                                   # the child defined it first: the layout's version replaces its @parent
            self.sections[name] = self.sections[name].replace(PARENT, content)
        else:
            self.sections[name] = content

    def yield_content(self, name: str, default: Any = "") -> str:
        content = self.sections.get(name)
        if content is None:
            return self.e(default) if not hasattr(default, "__html__") else self.s(default)
        return content.replace(PARENT, "")

    def has_section(self, name: str) -> bool:
        return name in self.sections

    # -- stacks ---------------------------------------------------------------------------------------------------------------------------------------
    def push(self, name: str, content: str) -> None:
        self.stacks.setdefault(name, []).append(content)

    def prepend(self, name: str, content: str) -> None:
        self.prepends.setdefault(name, []).append(content)

    def stack(self, name: str, default: str = "") -> str:
        parts = [*reversed(self.prepends.get(name, [])), *self.stacks.get(name, [])]
        return "".join(parts) if parts else default

    def once(self, key: str) -> bool:
        if key in self.onces:
            return False
        self.onces.add(key)
        return True

    # -- other views ---------------------------------------------------------------------------------------------------------------------------------
    def view_exists(self, name: str) -> bool:
        return self.engine.factory.exists(name)

    def include(self, name: str, data: dict[str, Any], scope: dict[str, Any]) -> str:
        merged = {**self.data, **{k: v for k, v in scope.items() if not k.startswith("__") and not is_undefined(v)}, **data}
        return self.engine.render_nested(name, merged, self)

    def include_first(self, names: Iterable[str], data: dict[str, Any], scope: dict[str, Any]) -> str:
        for name in names:
            if self.view_exists(name):
                return self.include(name, data, scope)
        raise FileNotFoundError(f"None of the views [{', '.join(names)}] exist.")

    def each(self, name: str, items: Any, variable: str, empty: str | None = None, _scope: dict[str, Any] | None = None) -> str:
        entries = list(items.items()) if isinstance(items, dict) else list(enumerate(items or []))
        if not entries:
            if empty is None:
                return ""
            return self.engine.render_nested(empty, dict(self.data), self) if self.view_exists(empty) else self.e(empty)
        return "".join(self.engine.render_nested(name, {**self.data, "key": key, variable: value}, self) for key, value in entries)

    def livewire_scripts(self) -> Markup:
        config = self.engine.app.make("config")
        base = "/" + str(config.get("livewire.path", "livewire")).strip("/")
        token = html.escape(str(self.helper("csrf_token")()), quote=True)
        return Markup(f'<script src="{base}/livewire.js" data-uri="{base}/update" data-upload="{base}/upload-file" data-csrf="{token}" defer></script>')

    def livewire(self, name: str, parameters: dict[str, Any] | None = None) -> Markup:
        return Markup(self.engine.app.make("livewire").marker(name, dict(parameters or {})))

    # -- components -------------------------------------------------------------------------------------------------------------------------------------
    def slot(self, content: str, attributes: dict[str, Any] | None = None) -> "Slot":
        return Slot(content, attributes)

    def component(self, name: str, attributes: dict[str, Any], slot: str = "", slots: dict[str, Any] | None = None) -> str:
        return self.component_call(name, attributes, lambda: (slot, slots or {}))

    def component_call(self, name: str, attributes: dict[str, Any], body: Callable[[], tuple[str, dict[str, Any]]]) -> str:
        """Render ``<x-name>``. Its attributes are visible to ``@aware`` in everything inside it, including the slot content, which is rendered first."""
        stack = self.engine.component_stack
        stack.append({**{k.replace("-", "_"): v for k, v in attributes.items()}, **attributes})
        try:
            slot, slots = body()
            return self.engine.render_component(name, attributes, Slot(slot), slots, self)
        finally:
            stack.pop()

    def props(self, declared: Any) -> None:
        names = list(declared.keys()) if isinstance(declared, dict) else list(declared)
        defaults = dict(declared) if isinstance(declared, dict) else {}
        given, resolved = self.component_attributes, {}
        for name in names:
            for key in (name, name.replace("_", "-")):
                if key in given:
                    resolved[name] = given[key]
                    break
            else:
                resolved[name] = defaults[name] if name in defaults else Undefined(name)
        consumed = {k for n in names for k in (n, n.replace("_", "-"))}
        self.props_resolved = resolved
        self.data["attributes"] = AttributeBag({k: v for k, v in given.items() if k not in consumed})
        self.engine.component_stack.append(resolved)
        self.pushed_props = True

    def prop(self, name: str) -> Any:
        return self.props_resolved[name]

    def aware(self, declared: Any) -> None:
        self.aware_defaults = dict(declared) if isinstance(declared, dict) else {}

    def aware_value(self, name: str) -> Any:
        stack = self.engine.component_stack
        for scope in reversed(stack[:max(0, len(stack) - (2 if self.pushed_props else 1))]):               # not this component's own entries
            if name in scope and not is_undefined(scope[name]):
                return scope[name]
        return self.aware_defaults.get(name, Undefined(name))


class Slot(Markup):
    """The content passed to a component: markup, with the attributes of its ``<x-slot>`` tag."""

    def __new__(cls, content: Any = "", attributes: dict[str, Any] | None = None) -> "Slot":
        instance = super().__new__(cls, content)
        instance.attributes = AttributeBag(attributes)
        return instance

    def is_empty(self) -> bool:
        return not str(self)

    def has_actual_content(self) -> bool:
        return bool(re.sub(r"<!--.*?-->", "", str(self), flags=re.S).strip())
