"""A component's state, as it travels to the browser and back: JSON, never pickle. Models become references that are loaded again on the next request."""

from __future__ import annotations

import datetime as dt
import typing
from typing import Any

from kitsune.support.helpers import import_string


class StateError(ValueError):
    pass


def dehydrate(value: Any, path: str = "") -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dt.datetime):
        return {"__d": value.isoformat(), "k": "datetime"}
    if isinstance(value, dt.date):
        return {"__d": value.isoformat(), "k": "date"}
    if isinstance(value, (list, tuple)):
        return [dehydrate(v, f"{path}.{i}") for i, v in enumerate(value)]
    if isinstance(value, dict):
        return {str(k): dehydrate(v, f"{path}.{k}") for k, v in value.items()}
    if hasattr(value, "get_key") and hasattr(value, "__table__"):
        return {"__m": f"{type(value).__module__}.{type(value).__qualname__}", "key": value.get_key()}
    if hasattr(value, "to_state"):
        return {"__s": f"{type(value).__module__}.{type(value).__qualname__}", "state": dehydrate(value.to_state(), path)}
    raise StateError(f"The property [{path.lstrip('.')}] holds a {type(value).__name__}, which cannot be stored in a component's state.")


async def hydrate(value: Any, hint: Any = None, allowed: tuple[str, ...] = ()) -> Any:
    """Rebuild a value from its JSON form. ``allowed`` lists the package prefixes a referenced class may come from (a snapshot is signed, but belt and braces)."""
    if isinstance(value, list):
        inner = typing.get_args(hint)[0] if typing.get_origin(hint) in (list, typing.List) and typing.get_args(hint) else None
        return [await hydrate(v, inner, allowed) for v in value]
    if isinstance(value, dict):
        if "__d" in value:
            moment = dt.datetime.fromisoformat(value["__d"])
            return moment.date() if value.get("k") == "date" else moment
        if "__m" in value:
            return await _load_model(value["__m"], value["key"], allowed)
        if "__s" in value:
            cls = _checked_class(value["__s"], allowed)
            return cls.from_state(await hydrate(value["state"], None, allowed))
        args = typing.get_args(hint)
        inner = args[1] if typing.get_origin(hint) in (dict, typing.Dict) and len(args) == 2 else None
        return {k: await hydrate(v, inner, allowed) for k, v in value.items()}
    return coerce(value, hint)


def coerce(value: Any, hint: Any) -> Any:
    """What a browser sends is text: bring it to the declared type (``int``, ``float``, ``bool``, ``str``, optionals of those)."""
    if value is None or hint is None:
        return value
    options = [a for a in typing.get_args(hint) if a is not type(None)] if typing.get_origin(hint) in (typing.Union, getattr(__import__("types"), "UnionType", typing.Union)) else [hint]
    for kind in options:
        try:
            if kind is bool:
                if isinstance(value, str):
                    return value.lower() in ("1", "true", "on", "yes")
                return bool(value)
            if kind is int and not isinstance(value, bool):
                return int(value) if value != "" else (None if len(options) < len(typing.get_args(hint)) else 0)
            if kind is float:
                return float(value) if value != "" else (None if len(options) < len(typing.get_args(hint)) else 0.0)
            if kind is str:
                return value if isinstance(value, str) else str(value)
        except (TypeError, ValueError):
            raise StateError(f"[{value}] cannot be used as {getattr(kind, '__name__', kind)}.") from None
    return value


def _checked_class(path: str, allowed: tuple[str, ...]) -> Any:
    if allowed and not path.startswith(allowed):
        raise StateError(f"[{path}] is not a class a component may hold.")
    return import_string(path)


async def _load_model(path: str, key: Any, allowed: tuple[str, ...]) -> Any:
    cls = _checked_class(path, allowed)
    if not hasattr(cls, "__table__"):
        raise StateError(f"[{path}] is not a model.")
    model = await cls.find(key)
    if model is None:
        raise StateError(f"The {cls.__name__} [{key}] no longer exists.")
    return model
