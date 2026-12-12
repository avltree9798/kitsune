"""Global helper functions (Laravel's ``helpers.php``)."""

from __future__ import annotations

import importlib
import os
from typing import Any, Callable

_MISSING = object()


def env(key: str, default: Any = None) -> Any:
    """Read an environment variable, casting ``true``/``false``/``null``/``(empty)`` like Laravel."""
    val = os.environ.get(key)
    if val is None:
        return default() if callable(default) else default
    low = val.lower()
    if low in ("true", "(true)"):
        return True
    if low in ("false", "(false)"):
        return False
    if low in ("null", "(null)"):
        return None
    if low in ("empty", "(empty)"):
        return ""
    return val


def value(v: Any, *args: Any) -> Any:
    return v(*args) if callable(v) else v


def tap(obj: Any, callback: Callable[[Any], Any] | None = None) -> Any:
    if callback:
        callback(obj)
    return obj


def class_basename(obj: Any) -> str:
    cls = obj if isinstance(obj, type) else type(obj)
    return cls.__name__


def import_string(path: str) -> Any:
    """Import ``package.module.Attr`` (or ``package.module:Attr``)."""
    if ":" in path:
        mod, attr = path.split(":", 1)
    else:
        mod, _, attr = path.rpartition(".")
    if not mod:
        return importlib.import_module(attr)
    return getattr(importlib.import_module(mod), attr)


def data_get(target: Any, key: str | list[str] | None, default: Any = None) -> Any:
    """Fetch a value from nested dicts/lists/objects using dot notation. ``*`` expands lists."""
    if key is None:
        return target
    segments = key.split(".") if isinstance(key, str) else list(key)
    for i, seg in enumerate(segments):
        if seg == "*":
            if isinstance(target, dict):
                target = list(target.values())
            if not isinstance(target, (list, tuple)):
                return value(default)
            rest = segments[i + 1:]
            return [data_get(item, rest, default) if rest else item for item in target]
        if isinstance(target, dict) and seg in target:
            target = target[seg]
        elif isinstance(target, (list, tuple)) and seg.lstrip("-").isdigit() and -len(target) <= int(seg) < len(target):
            target = target[int(seg)]
        elif not isinstance(target, (dict, list, tuple)) and hasattr(target, seg):
            target = getattr(target, seg)
        else:
            return value(default)
    return target


def data_has(target: Any, key: str) -> bool:
    return data_get(target, key, _MISSING) is not _MISSING


def data_set(target: dict, key: str, val: Any, overwrite: bool = True) -> dict:
    """Set a nested dict value using dot notation (``*`` is not supported here)."""
    segments = key.split(".")
    cur = target
    for seg in segments[:-1]:
        nxt = cur.get(seg) if isinstance(cur, dict) else None
        if not isinstance(nxt, (dict, list)):
            nxt = {}
            cur[seg] = nxt
        cur = nxt
    last = segments[-1]
    if isinstance(cur, dict) and (overwrite or last not in cur):
        cur[last] = val
    return target


def data_forget(target: dict, key: str) -> None:
    segments = key.split(".")
    cur: Any = target
    for seg in segments[:-1]:
        if not isinstance(cur, dict) or seg not in cur:
            return
        cur = cur[seg]
    if isinstance(cur, dict):
        cur.pop(segments[-1], None)


def blank(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip() == ""
    if isinstance(v, (bool, int, float)):
        return False
    try:
        return len(v) == 0
    except TypeError:
        return False


def filled(v: Any) -> bool:
    return not blank(v)
