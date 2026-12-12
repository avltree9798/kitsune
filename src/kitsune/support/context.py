"""``Context``: request-scoped data that follows the work (into logs and queued jobs) without being passed around."""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterator

_visible: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("kitsune_context", default={})
_hidden: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("kitsune_context_hidden", default={})


class ContextStore:
    def add(self, key: str | dict[str, Any], value: Any = None) -> "ContextStore":
        for k, v in (key.items() if isinstance(key, dict) else [(key, value)]):
            _visible.set({**_visible.get(), k: v})
        return self

    def add_hidden(self, key: str, value: Any) -> "ContextStore":
        _hidden.set({**_hidden.get(), key: value})
        return self

    def get(self, key: str, default: Any = None) -> Any:
        return _visible.get().get(key, default)

    def get_hidden(self, key: str, default: Any = None) -> Any:
        return _hidden.get().get(key, default)

    def has(self, key: str) -> bool:
        return key in _visible.get()

    def all(self) -> dict[str, Any]:
        return dict(_visible.get())

    def all_hidden(self) -> dict[str, Any]:
        return dict(_hidden.get())

    def forget(self, *keys: str) -> "ContextStore":
        _visible.set({k: v for k, v in _visible.get().items() if k not in keys})
        return self

    def push(self, key: str, *values: Any) -> "ContextStore":
        return self.add(key, [*(_visible.get().get(key) or []), *values])

    def pull(self, key: str, default: Any = None) -> Any:
        value = self.get(key, default)
        self.forget(key)
        return value

    def remember(self, key: str, callback: Any) -> Any:
        if not self.has(key):
            self.add(key, callback() if callable(callback) else callback)
        return self.get(key)

    def flush(self) -> "ContextStore":
        _visible.set({})
        _hidden.set({})
        return self

    @contextmanager
    def scope(self) -> Iterator[None]:
        """Changes made inside the block are undone afterwards (the HTTP kernel wraps each request in one)."""
        tokens = (_visible.set(dict(_visible.get())), _hidden.set(dict(_hidden.get())))
        try:
            yield
        finally:
            _visible.reset(tokens[0])
            _hidden.reset(tokens[1])

    def dehydrate(self) -> dict[str, Any]:
        """Serialisable snapshot for queued jobs (hidden data is included: it is for the application, not for logs)."""
        return {"data": self.all(), "hidden": self.all_hidden()}

    def hydrate(self, snapshot: dict[str, Any] | None) -> None:
        if snapshot:
            _visible.set(dict(snapshot.get("data", {})))
            _hidden.set(dict(snapshot.get("hidden", {})))


Context = ContextStore()
