"""``Livewire.test``: drive a component without a browser (mount it, set properties, call actions) and assert on what it did."""

from __future__ import annotations

import json
import re
from html import unescape
from typing import Any

from kitsune.support.str import Str


class Testable:
    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self.snapshot: dict[str, Any] = {}
        self.html = ""
        self.effects: dict[str, Any] = {}
        self.dispatched: list[dict[str, Any]] = []
        self.redirected: str | None = None

    @classmethod
    async def create(cls, manager: Any, component: Any, parameters: dict[str, Any] | None = None) -> "Testable":
        name = component
        if not isinstance(component, str):
            name = Str.kebab(component.__name__)
            manager.component(name, component)
        testable = cls(manager)
        testable.html = await manager.mount(name, parameters or {})
        testable.snapshot = json.loads(unescape(re.search(r'wire:snapshot="([^"]*)"', testable.html).group(1)))
        return testable

    async def _send(self, updates: dict[str, Any], calls: list[dict[str, Any]]) -> "Testable":
        result = await self.manager._update_one({"snapshot": json.dumps(self.snapshot), "updates": updates, "calls": calls})
        self.snapshot = json.loads(result["snapshot"])
        self.effects = result["effects"]
        if self.effects.get("html"):
            self.html = self.effects["html"]
        self.dispatched.extend(self.effects.get("dispatches", []))
        self.redirected = self.effects.get("redirect", self.redirected)
        return self

    async def set(self, path: str, value: Any) -> "Testable":
        return await self._send({path: value}, [])

    async def call(self, method: str, *parameters: Any) -> "Testable":
        return await self._send({}, [{"method": method, "params": list(parameters)}])

    async def refresh(self) -> "Testable":
        return await self._send({}, [{"method": "$refresh"}])

    def get(self, path: str) -> Any:
        value: Any = self.snapshot["data"]
        for key in path.split("."):
            value = value[int(key)] if isinstance(value, list) else value[key]
        return value

    # -- assertions ---------------------------------------------------------------------------------------------------------------------------------
    def assert_set(self, path: str, expected: Any) -> "Testable":
        actual = self.get(path)
        assert actual == expected, f"Expected [{path}] to be {expected!r}, but it is {actual!r}."
        return self

    def assert_see(self, text: str) -> "Testable":
        assert text in unescape(re.sub(r"<[^>]+>", "", self.html)) or text in self.html, f"Did not see [{text}] in the component's HTML."
        return self

    def assert_dont_see(self, text: str) -> "Testable":
        assert text not in unescape(re.sub(r"<[^>]+>", "", self.html)) and text not in self.html, f"Saw unexpected [{text}] in the component's HTML."
        return self

    def assert_has_errors(self, *fields: str) -> "Testable":
        errors = self.snapshot["memo"]["errors"]
        assert errors if not fields else all(f in errors for f in fields), f"Expected validation errors{' for ' + ', '.join(fields) if fields else ''}; there are {list(errors)}."
        return self

    def assert_has_no_errors(self, *fields: str) -> "Testable":
        errors = self.snapshot["memo"]["errors"]
        assert not errors if not fields else not any(f in errors for f in fields), f"Unexpected validation errors: {list(errors)}."
        return self

    def assert_dispatched(self, event: str, /, **parameters: Any) -> "Testable":
        found = [d for d in self.dispatched if d["name"] == event and all(d["params"].get(k) == v for k, v in parameters.items())]
        assert found, f"The [{event}] event was not dispatched (dispatched: {[d['name'] for d in self.dispatched]})."
        return self

    def assert_not_dispatched(self, event: str) -> "Testable":
        assert not [d for d in self.dispatched if d["name"] == event], f"The [{event}] event was unexpectedly dispatched."
        return self

    def assert_redirect(self, url: str | None = None) -> "Testable":
        assert self.redirected is not None, "The component did not redirect."
        assert url is None or self.redirected == url, f"Redirected to [{self.redirected}], not [{url}]."
        return self
