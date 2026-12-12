"""MessageBag: the container for validation errors (Laravel's ``MessageBag``)."""

from __future__ import annotations

from typing import Iterator

from kitsune.support.str import Str


class MessageBag:
    def __init__(self, messages: dict[str, list[str] | str] | None = None) -> None:
        self._messages: dict[str, list[str]] = {}
        for key, msgs in (messages or {}).items():
            for m in ([msgs] if isinstance(msgs, str) else msgs):
                self.add(key, m)

    def add(self, key: str, message: str) -> "MessageBag":
        bucket = self._messages.setdefault(key, [])
        if message not in bucket:
            bucket.append(message)
        return self

    def merge(self, other: "MessageBag | dict") -> "MessageBag":
        items = other.to_dict() if isinstance(other, MessageBag) else other
        for k, v in items.items():
            for m in v:
                self.add(k, m)
        return self

    def has(self, key: str | list[str]) -> bool:
        keys = [key] if isinstance(key, str) else key
        return all(self._match(k) for k in keys)

    def has_any(self, keys: list[str]) -> bool:
        return any(self._match(k) for k in keys)

    def _match(self, key: str) -> list[str]:
        if "*" in key:
            out: list[str] = []
            for k, v in self._messages.items():
                if Str.is_(key, k):
                    out.extend(v)
            return out
        return self._messages.get(key, [])

    def get(self, key: str, default: list[str] | None = None) -> list[str]:
        return list(self._match(key)) or (default or [])

    def first(self, key: str | None = None, default: str = "") -> str:
        if key is None:
            all_ = self.all()
            return all_[0] if all_ else default
        found = self._match(key)
        return found[0] if found else default

    def all(self) -> list[str]:
        return [m for msgs in self._messages.values() for m in msgs]

    def keys(self) -> list[str]:
        return list(self._messages)

    def to_dict(self) -> dict[str, list[str]]:
        return {k: list(v) for k, v in self._messages.items()}

    def is_empty(self) -> bool:
        return not self._messages

    def is_not_empty(self) -> bool:
        return bool(self._messages)

    any = is_not_empty

    def count(self) -> int:
        return len(self.all())

    def __len__(self) -> int:
        return self.count()

    def __bool__(self) -> bool:
        return True  # an empty bag is still a usable object in templates

    def __iter__(self) -> Iterator[str]:
        return iter(self.all())

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.has(key)

    def __getitem__(self, key: str) -> list[str]:
        return self.get(key)

    def __json__(self) -> dict[str, list[str]]:
        return self.to_dict()
