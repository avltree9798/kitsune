"""The Livewire manager: finds components, renders them with a signed snapshot of their state, and applies what the browser sends back."""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import html
import importlib
import inspect
import json
import re
import secrets
from typing import Any

from markupsafe import Markup

from kitsune.livewire.component import Component
from kitsune.livewire.state import dehydrate, hydrate
from kitsune.livewire.uploads import PREFIX
from kitsune.support.str import Str
from kitsune.validation.exceptions import ValidationException
from kitsune.validation.message_bag import MessageBag

MARKER = "<!--livewire:{id}-->"
MARKER_RE = re.compile(r"<!--livewire:([0-9a-f]{16})-->")
_PENDING: contextvars.ContextVar[dict[str, dict[str, Any]] | None] = contextvars.ContextVar("livewire_pending", default=None)
ROOT_TAG = re.compile(r"<([A-Za-z][A-Za-z0-9-]*)(\s|>|/>)")


class LivewireError(RuntimeError):
    pass


class Livewire:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.components: dict[str, type[Component]] = {}
        self.stack: list[Component] = []                     # components being rendered right now (a render is synchronous, so this is exact)
        self.counters: list[int] = []

    # -- registry ---------------------------------------------------------------------------------------------------------------------------------------
    def component(self, name: str, cls: type[Component]) -> None:
        self.components[name] = cls

    def resolve(self, name: str) -> type[Component]:
        """A registered name, or ``app.livewire.<name>`` by convention. Nothing else: the browser cannot name an arbitrary class."""
        if name in self.components:
            return self.components[name]
        volt = self.app.make("volt").component(name) if re.fullmatch(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", name) else None
        if volt is not None:
            return volt
        if not re.fullmatch(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", name):
            raise LivewireError(f"[{name}] is not a valid component name.")
        parts = [p.replace("-", "_") for p in name.split(".")]
        package = self.app.make("config").get("livewire.namespace", "app.livewire")
        module = f"{package}.{'.'.join(parts)}"
        try:
            imported = importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name and module.startswith(exc.name):
                raise LivewireError(f"Unable to find a component named [{name}].") from None
            raise
        cls = getattr(imported, Str.studly(parts[-1]), None)
        if not (inspect.isclass(cls) and issubclass(cls, Component)):
            raise LivewireError(f"Unable to find a component named [{name}].")
        return cls

    # -- signing ------------------------------------------------------------------------------------------------------------------------------------------
    def _key(self) -> bytes:
        key = str(self.app.make("config").get("app.key", ""))
        if key.startswith("base64:"):
            import base64

            return base64.b64decode(key[7:])
        return key.encode()

    def checksum(self, data: Any, memo: Any) -> str:
        payload = json.dumps({"data": data, "memo": memo}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hmac.new(self._key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def snapshot(self, component: Component) -> dict[str, Any]:
        data = {k: dehydrate(v, k) for k, v in component.public_state().items()}
        memo: dict[str, Any] = {"id": component._id, "name": component._name, "children": component._children,
                                "listeners": component.event_listeners(), "lazy": False, "errors": component._errors.to_dict()}
        return {"data": data, "memo": memo, "checksum": self.checksum(data, memo)}

    def verify(self, snapshot: dict[str, Any]) -> None:
        expected = self.checksum(snapshot.get("data"), snapshot.get("memo"))
        if not hmac.compare_digest(str(snapshot.get("checksum", "")), expected):
            raise LivewireError("The component's state has been tampered with.")

    async def test(self, component: Any, parameters: dict[str, Any] | None = None) -> Any:
        """``(await Livewire.test(Counter)).call("increment").assert_set("count", 1)`` (awaiting each step): a component, driven without a browser."""
        from kitsune.livewire.testing import Testable

        return await Testable.create(self, component, parameters)

    # -- creating and rendering ------------------------------------------------------------------------------------------------------------------------
    def _instantiate(self, name: str, component_id: str | None = None) -> Component:
        cls = self.resolve(name)
        component = cls()
        component._name, component._app = name, self.app
        component._id = component_id or secrets.token_hex(8)
        return component

    async def _call(self, component: Component, method: str, *args: Any) -> Any:
        function = getattr(component, method, None)
        if function is None:
            return None
        result = function(*args)
        return await result if inspect.isawaitable(result) else result

    async def mount(self, name: str, parameters: dict[str, Any] | None = None, parent: Component | None = None, key: str | None = None) -> str:
        """The HTML of a new component (with the attributes that let the browser take it over)."""
        component = self._instantiate(name)
        component._children = {}
        await self._call(component, "boot")
        mount = getattr(component, "mount", None)
        if mount is not None:
            await self._call_mount(component, parameters or {})
        else:
            for k, v in (parameters or {}).items():
                if k in component.public_state():
                    setattr(component, k, v)
        await self._call(component, "booted")
        if component.lazy:
            html_text = self._attach(component, component.placeholder(), lazy=True, parameters=parameters or {})
        else:
            html_text = await self.render(component)
        return html_text

    async def _call_mount(self, component: Component, parameters: dict[str, Any]) -> None:
        signature = inspect.signature(component.mount)
        accepts_all = any(p.kind is p.VAR_KEYWORD for p in signature.parameters.values())
        arguments = {k.replace("-", "_"): v for k, v in parameters.items() if accepts_all or k.replace("-", "_") in signature.parameters}
        result = component.mount(**arguments)
        if inspect.isawaitable(result):
            await result

    async def render(self, component: Component) -> str:
        view = component.render()
        factory = self.app.make("view")
        data = {**component.public_state(), "errors": component._errors, "this": component}
        for name, method in inspect.getmembers(type(component), predicate=inspect.isfunction):
            if hasattr(method, "_livewire_computed"):
                value = getattr(component, name)()
                data[name] = await value if inspect.isawaitable(value) else value
        for name in component.action_names():
            data.setdefault(name, getattr(component, name))
        component._seen_children = set()
        self.stack.append(component)
        self.counters.append(0)
        try:
            inline = isinstance(view, Markup) or not re.fullmatch(r"[\w.:-]+", str(view))                # a view name, or Blade source
            rendered = factory.blade.render_string(str(view), data) if inline else factory.render(str(view), data)
        finally:
            self.stack.pop()
            self.counters.pop()
        body = await self.resolve_markers(rendered, component)
        component._children = {k: v for k, v in component._children.items() if k in component._seen_children}
        return self._attach(component, body)

    def _attach(self, component: Component, body: str, lazy: bool = False, parameters: dict[str, Any] | None = None) -> str:
        """Put the identity and snapshot on the root element of the component's HTML."""
        match = ROOT_TAG.search(body)
        if match is None:
            raise LivewireError(f"The [{component._name}] component must render a root HTML element.")
        snapshot = self.snapshot(component)
        snapshot["memo"]["lazy"] = lazy
        if lazy:
            snapshot["memo"]["params"] = parameters or {}
        snapshot["checksum"] = self.checksum(snapshot["data"], snapshot["memo"])
        attributes = f' wire:id="{component._id}" wire:name="{html.escape(component._name)}" wire:snapshot="{html.escape(json.dumps(snapshot, separators=(",", ":")), quote=True)}"'
        if lazy:
            attributes += " wire:lazy"
        end = match.end(1)
        return body[:end] + attributes + body[end:]

    # -- children --------------------------------------------------------------------------------------------------------------------------------------
    def marker(self, name: str, parameters: dict[str, Any]) -> str:
        """What a template's ``<livewire:name />`` produces while it renders: a marker, replaced by the real component once the (async) mounting is done."""
        pending = _PENDING.get()
        if pending is None:
            pending = {}
            _PENDING.set(pending)
        identifier = secrets.token_hex(8)
        parent = self.stack[-1] if self.stack else None
        key = None
        if parent is not None:
            key = str(parameters.get("key") or parameters.get("wire:key") or f"{name}:{self.counters[-1]}")
            self.counters[-1] += 1
        pending[identifier] = {"name": name, "parameters": {k: v for k, v in parameters.items() if k not in ("key", "wire:key")}, "parent": parent, "key": key}
        return MARKER.format(id=identifier)

    async def resolve_markers(self, text: str, owner: Component | None = None) -> str:
        pending = _PENDING.get() or {}
        while True:
            match = MARKER_RE.search(text)
            if match is None or match.group(1) not in pending:
                return text
            entry = pending.pop(match.group(1))
            parent: Component | None = entry["parent"]
            if parent is not None and entry["key"] in parent._children:
                parent._seen_children.add(entry["key"])
                child = f'<div wire:id="{parent._children[entry["key"]]["id"]}" wire:stub></div>'
            else:
                child = await self.mount(entry["name"], entry["parameters"], parent, entry["key"])
                if parent is not None:
                    identifier = re.search(r'wire:id="([0-9a-f]+)"', child)
                    parent._children[entry["key"]] = {"id": identifier.group(1) if identifier else "", "tag": "div"}
                    parent._seen_children.add(entry["key"])
            text = text[:match.start()] + child + text[match.end():]

    async def finish_page(self, text: str) -> str:
        """Replace the markers a page's own ``@livewire`` tags left behind."""
        return await self.resolve_markers(text, None)

    # -- updates ----------------------------------------------------------------------------------------------------------------------------------------
    async def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        results = []
        for item in payload.get("components", []):
            results.append(await self._update_one(item))
        return {"components": results}

    async def _update_one(self, item: dict[str, Any]) -> dict[str, Any]:
        snapshot = json.loads(item["snapshot"]) if isinstance(item.get("snapshot"), str) else item.get("snapshot")
        if not isinstance(snapshot, dict):
            raise LivewireError("A component update needs a snapshot.")
        self.verify(snapshot)
        memo = snapshot["memo"]
        component = self._instantiate(memo["name"], memo["id"])
        component._children = {k: dict(v) for k, v in memo.get("children", {}).items()}
        component._errors = MessageBag(memo.get("errors", {}))
        hints = component.hints()
        allowed = tuple(self.app.make("config").get("livewire.allowed_state_packages", ()) or ())
        for name, value in snapshot["data"].items():
            setattr(component, name, await hydrate(value, hints.get(name), allowed))
        await self._call(component, "boot")
        await self._call(component, "hydrate")
        await self._call(component, "booted")
        try:
            if memo.get("lazy") and hasattr(component, "mount"):  # the placeholder is being replaced: this is the first real mount
                await self._call_mount(component, memo.get("params", {}))
            for path, value in (item.get("updates") or {}).items():
                await self._apply_update(component, path, value, hints, allowed)
            for call in item.get("calls") or []:
                await self._apply_call(component, call)
        except ValidationException as exc:
            component._errors.merge(exc.errors)
        await self._call(component, "dehydrate")
        effects: dict[str, Any] = {}
        if component._redirect:
            effects["redirect"] = component._redirect
        if component._dispatches:
            effects["dispatches"] = component._dispatches
        if component._scripts:
            effects["xjs"] = component._scripts
        if not component._skip_render:
            effects["html"] = await self.render(component)
        else:
            effects["html"] = None
        new = self.snapshot(component)
        return {"snapshot": json.dumps(new, separators=(",", ":")), "effects": effects}

    async def _apply_update(self, component: Component, path: str, value: Any, hints: dict[str, Any], allowed: tuple[str, ...]) -> None:
        head, _, rest = path.partition(".")
        if head in component.locked or head not in component.public_state():
            raise LivewireError(f"The property [{head}] cannot be updated from the browser.")
        value = self._revive_uploads(value)
        value = await hydrate(value, hints.get(head) if not rest else None, allowed)
        try:
            await self._set_value(component, head, rest, value)
        except (IndexError, KeyError, TypeError, ValueError):
            raise LivewireError(f"The property [{path}] cannot be updated that way.") from None

    async def _set_value(self, component: Component, head: str, rest: str, value: Any) -> None:
        path = f"{head}.{rest}" if rest else head
        await self._call(component, "updating", path, value)
        if not rest:
            await self._call(component, f"updating_{head}", value)
        if rest:
            target = getattr(component, head)
            keys = rest.split(".")
            for k in keys[:-1]:
                target = target[int(k)] if isinstance(target, list) else target[k]
            last = keys[-1]
            if isinstance(target, list):
                target[int(last)] = value
            else:
                target[last] = value
        else:
            setattr(component, head, value)
        await self._call(component, "updated", path, value)
        if not rest:
            await self._call(component, f"updated_{head}", value)

    def _revive_uploads(self, value: Any) -> Any:
        if isinstance(value, list):
            return [self._revive_uploads(v) for v in value]
        if isinstance(value, str) and value.startswith(PREFIX):
            revived = self.uploads.revive(value)
            if revived is None:
                raise LivewireError("That upload is not valid (any more).")
            return revived
        return value

    async def _apply_call(self, component: Component, call: dict[str, Any]) -> None:
        method, params = str(call.get("method", "")), call.get("params") or []
        if method == "__lazy":
            return
        if method == "$refresh":
            return
        if method == "$set":
            await self._apply_update(component, str(params[0]), params[1], component.hints(), ())
            return
        if method == "$toggle":
            await self._apply_update(component, str(params[0]), not getattr(component, str(params[0])), component.hints(), ())
            return
        if method not in component.action_names() | set(component.event_listeners().values()):
            raise LivewireError(f"[{method}] is not an action of the [{component._name}] component.")
        function = getattr(component, method)
        result = function(*params)
        if inspect.isawaitable(result):
            await result
