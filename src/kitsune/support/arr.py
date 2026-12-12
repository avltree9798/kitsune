"""``Arr``: helpers for lists and dicts (Laravel's ``Arr``)."""

from __future__ import annotations

import random
from typing import Any, Callable

from kitsune.support.helpers import data_forget, data_get, data_has, data_set


class Arr:
    get = staticmethod(data_get)
    has = staticmethod(data_has)

    @staticmethod
    def set(target: dict, key: str, value: Any) -> dict:
        return data_set(target, key, value)

    @staticmethod
    def forget(target: dict, *keys: str) -> dict:
        for k in keys:
            data_forget(target, k)
        return target

    @staticmethod
    def only(target: dict, keys: list[str]) -> dict:
        return {k: v for k, v in target.items() if k in keys}

    @staticmethod
    def except_(target: dict, keys: list[str]) -> dict:
        return {k: v for k, v in target.items() if k not in keys}

    @staticmethod
    def wrap(value: Any) -> list:
        return [] if value is None else list(value) if isinstance(value, (list, tuple, set)) else [value]

    @staticmethod
    def flatten(items: list, depth: float = float("inf")) -> list:
        out: list = []
        for item in items:
            if isinstance(item, (list, tuple)) and depth > 0:
                out.extend(Arr.flatten(list(item), depth - 1))
            else:
                out.append(item)
        return out

    @staticmethod
    def collapse(items: list) -> list:
        return [x for item in items if isinstance(item, (list, tuple)) for x in item]

    @staticmethod
    def dot(target: dict, prepend: str = "") -> dict:
        out: dict[str, Any] = {}
        for k, v in target.items():
            if isinstance(v, dict) and v:
                out.update(Arr.dot(v, f"{prepend}{k}."))
            else:
                out[f"{prepend}{k}"] = v
        return out

    @staticmethod
    def undot(flat: dict) -> dict:
        out: dict = {}
        for k, v in flat.items():
            data_set(out, k, v)
        return out

    @staticmethod
    def pluck(items: list, value: str, key_by: str | None = None) -> list | dict:
        """``pluck(rows, "name")`` -> list of names; ``pluck(rows, "name", "id")`` -> ``{id: name}`` (value first, as in Laravel)."""
        if key_by is None:
            return [data_get(i, value) for i in items]
        return {data_get(i, key_by): data_get(i, value) for i in items}

    @staticmethod
    def first(items: list, callback: Callable[[Any], bool] | None = None, default: Any = None) -> Any:
        for item in items:
            if callback is None or callback(item):
                return item
        return default

    @staticmethod
    def last(items: list, callback: Callable[[Any], bool] | None = None, default: Any = None) -> Any:
        return Arr.first(list(reversed(items)), callback, default)

    @staticmethod
    def where(target: dict | list, callback: Callable[[Any], bool]) -> dict | list:
        if isinstance(target, dict):
            return {k: v for k, v in target.items() if callback(v)}
        return [v for v in target if callback(v)]

    @staticmethod
    def divide(target: dict) -> tuple[list, list]:
        return list(target.keys()), list(target.values())

    @staticmethod
    def prepend(items: list, value: Any) -> list:
        return [value, *items]

    @staticmethod
    def shuffle(items: list) -> list:
        out = list(items)
        random.shuffle(out)
        return out

    @staticmethod
    def sort_recursive(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: Arr.sort_recursive(value[k]) for k in sorted(value)}
        if isinstance(value, list):
            return sorted((Arr.sort_recursive(v) for v in value), key=lambda x: (str(type(x)), x if not isinstance(x, (dict, list)) else str(x)))
        return value

    @staticmethod
    def is_assoc(value: Any) -> bool:
        return isinstance(value, dict)

    @staticmethod
    def is_list(value: Any) -> bool:
        return isinstance(value, list)

    @staticmethod
    def query(target: dict) -> str:
        from urllib.parse import urlencode

        return urlencode(Arr.dot(target) if any(isinstance(v, dict) for v in target.values()) else target, doseq=True)
