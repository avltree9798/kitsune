"""Make request strings safe to compare with typed columns.

SQLite and MySQL silently coerce ``'5'`` to ``5``; PostgreSQL does not, and a ``str`` bound to an integer column is an
error. Route parameters and form fields always arrive as strings, so values are converted to the column's type first.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from kitsune.container import unwrap_optional

_INT = re.compile(r"^[+-]?\d+$")


class NotCoercible(ValueError):
    """The value cannot possibly match a column of that type (e.g. ``'abc'`` for an integer id)."""


def kind_of_type(type_name: str) -> str:
    """Classify a reflected SQL type name as ``int``, ``float``, ``uuid`` or ``str``."""
    t = type_name.lower()
    if "int" in t and "point" not in t and "interval" not in t:
        return "int"
    if any(k in t for k in ("decimal", "numeric", "float", "double", "real")):
        return "float"
    if t == "uuid":
        return "uuid"
    return "str"


def kind_of_annotation(annotation: Any) -> str:
    ann = unwrap_optional(annotation)
    if ann is bool:
        return "str"          # booleans are not keys: leave them to the driver
    if ann is int:
        return "int"
    if ann is float:
        return "float"
    if ann is uuid.UUID:
        return "uuid"
    return "str"


def coerce(value: Any, kind: str) -> Any:
    """Convert ``value`` to ``kind``; raise :class:`NotCoercible` when that is impossible."""
    if kind == "int":
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and _INT.match(value.strip()):
            return int(value.strip())
        raise NotCoercible(value)
    if kind == "float":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        try:
            return float(str(value).strip())
        except ValueError:
            raise NotCoercible(value)
    if kind == "uuid":
        try:
            return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        except ValueError:
            raise NotCoercible(value)
    return value


def coerce_for_model(model_cls: type, column: str, value: Any) -> Any:
    """Coerce ``value`` to the Python type declared for ``column`` on a Pyloquent model."""
    field = model_cls.model_fields.get(column)  # type: ignore[attr-defined]
    if field is None:
        return value
    return coerce(value, kind_of_annotation(field.annotation))


async def coerce_for_column(db: Any, table: str, column: str, value: Any) -> Any:
    """Coerce ``value`` to the reflected type of ``table.column`` (reflection is cached per application)."""
    cache: dict[tuple[str, str], str] = db.__dict__.setdefault("_column_kinds", {})
    key = (table, column)
    if key not in cache:
        kind = "str"
        for col in await db.app.make("schema").get_columns(table):
            if col.get("name") == column:
                kind = kind_of_type(str(col.get("type", "")))
                break
        cache[key] = kind
    return coerce(value, cache[key])
