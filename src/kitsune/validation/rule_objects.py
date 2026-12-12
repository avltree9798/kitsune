"""Fluent rule objects: ``Rule.unique(...)``, ``Rule.in_(...)``, ``Password.min(8)`` ..."""

from __future__ import annotations

import inspect
import re
from typing import Any, Callable

from kitsune.database.coerce import NotCoercible, coerce_for_column
from kitsune.validation.rules import MISSING


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


class _DbRule:
    def __init__(self, table: str, column: str | None = None) -> None:
        self.table = table
        self.column = column
        self.wheres: list[tuple[str, Any, Any]] = []

    def where(self, column: str, value: Any, operator: str = "=") -> "_DbRule":
        self.wheres.append((column, operator, value))
        return self

    def where_not(self, column: str, value: Any) -> "_DbRule":
        return self.where(column, value, "!=")

    def where_null(self, column: str) -> "_DbRule":
        self.wheres.append((column, "is", None))
        return self

    def _query(self, validator: Any, attribute: str) -> tuple[Any, str]:
        conn, table = (self.table.split(".", 1) if "." in self.table else (None, self.table))
        column = self.column or validator.plain_attribute(attribute)
        q = validator.db(conn).table(table)
        for col, op, val in self.wheres:
            q = q.where_null(col) if op == "is" and val is None else q.where(col, op, val)
        return q, column


class UniqueRule(_DbRule):
    def __init__(self, table: str, column: str | None = None) -> None:
        super().__init__(table, column)
        self._ignore: Any = None
        self._id_column = "id"

    def ignore(self, id_or_model: Any, id_column: str | None = None) -> "UniqueRule":
        if hasattr(id_or_model, "get_key"):
            self._id_column = id_column or id_or_model.get_key_name()
            self._ignore = id_or_model.get_key()
        else:
            self._ignore = id_or_model
            self._id_column = id_column or "id"
        return self

    async def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any) -> None:
        q, column = self._query(validator, attribute)
        table = self.table.split(".", 1)[-1]
        try:
            q = q.where(column, await coerce_for_column(validator.database(), table, column, value))
            if self._ignore is not None:
                q = q.where(self._id_column, "!=", await coerce_for_column(validator.database(), table, self._id_column, self._ignore))
        except NotCoercible:
            return                       # cannot collide with an existing value
        if await q.count() > 0:
            fail("The :attribute has already been taken.")


class ExistsRule(_DbRule):
    async def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any) -> None:
        q, column = self._query(validator, attribute)
        table = self.table.split(".", 1)[-1]
        db = validator.database()
        try:
            if isinstance(value, list):
                uniq = list(dict.fromkeys([await coerce_for_column(db, table, column, x) for x in value]))
                ok = await q.where_in(column, uniq).count() == len(uniq)
            else:
                ok = await q.where(column, await coerce_for_column(db, table, column, value)).count() > 0
        except NotCoercible:
            ok = False
        if not ok:
            fail("The selected :attribute is invalid.")


class InRule:
    def __init__(self, values: list[Any], negate: bool = False) -> None:
        self.values = [str(v) for v in values]
        self.negate = negate

    def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any = None) -> None:
        inside = str(value) in self.values
        if inside == self.negate:
            fail("The selected :attribute is invalid.")


class EnumRule:
    def __init__(self, enum_cls: Any) -> None:
        self.enum_cls = enum_cls

    def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any = None) -> None:
        try:
            self.enum_cls(value)
        except ValueError:
            fail("The selected :attribute is invalid.")


class RequiredIfRule:
    implicit = True   # must run even when the field is absent or blank

    def __init__(self, condition: Any) -> None:
        self.condition = condition

    async def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any = None) -> None:
        cond = await _maybe(self.condition() if callable(self.condition) else self.condition)
        if cond and (value is MISSING or value is None or (isinstance(value, str) and not value.strip())):
            fail("The :attribute field is required.")


class AnyOfRule:
    """Passes when the value satisfies at least one of several rule sets."""

    def __init__(self, rule_sets: list[Any]) -> None:
        self.rule_sets = rule_sets

    async def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any) -> None:
        from kitsune.validation.validator import Validator

        for rules in self.rule_sets:
            if await Validator(validator.data, {attribute: rules}, app=validator.app).passes():
                return
        fail("The :attribute field is invalid.")


class _ConditionRule:
    """Base for ``Rule.exclude_if`` / ``Rule.prohibited_if``: a bool or a (possibly async) callable."""

    implicit = True

    def __init__(self, condition: Any) -> None:
        self.condition = condition

    async def active(self) -> bool:
        return bool(await _maybe(self.condition() if callable(self.condition) else self.condition))


class ExcludeIfRule(_ConditionRule):
    async def excludes(self, validator: Any, attribute: str) -> bool:
        return await self.active()

    def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any) -> None:
        return None


class ProhibitedIfRule(_ConditionRule):
    async def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any) -> None:
        if await self.active() and value is not MISSING and value not in (None, "", [], {}):
            fail("The :attribute field is prohibited.")


class DimensionsRule:
    """Fluent image-dimension constraints: ``Rule.dimensions().min_width(100).ratio(3 / 2)``."""

    def __init__(self) -> None:
        self.constraints: dict[str, Any] = {}

    def _set(self, key: str, value: Any) -> "DimensionsRule":
        self.constraints[key] = value
        return self

    def min_width(self, n: int) -> "DimensionsRule": return self._set("min_width", n)
    def max_width(self, n: int) -> "DimensionsRule": return self._set("max_width", n)
    def min_height(self, n: int) -> "DimensionsRule": return self._set("min_height", n)
    def max_height(self, n: int) -> "DimensionsRule": return self._set("max_height", n)
    def width(self, n: int) -> "DimensionsRule": return self._set("width", n)
    def height(self, n: int) -> "DimensionsRule": return self._set("height", n)
    def ratio(self, r: float) -> "DimensionsRule": return self._set("ratio", r)

    def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any) -> None:
        from kitsune.validation.rules import RULES

        params = [f"{k}={v}" for k, v in self.constraints.items()]
        if not RULES["dimensions"](validator, attribute, value, params):
            fail("The :attribute field has invalid image dimensions.")


class Rule:
    """Namespace of fluent rule builders (Laravel's ``Illuminate\\Validation\\Rule``)."""

    @staticmethod
    def unique(table: str, column: str | None = None) -> UniqueRule:
        return UniqueRule(table, column)

    @staticmethod
    def exists(table: str, column: str | None = None) -> ExistsRule:
        return ExistsRule(table, column)

    @staticmethod
    def in_(values: list[Any]) -> InRule:
        return InRule(values)

    @staticmethod
    def not_in(values: list[Any]) -> InRule:
        return InRule(values, negate=True)

    @staticmethod
    def enum(enum_cls: Any) -> EnumRule:
        return EnumRule(enum_cls)

    @staticmethod
    def required_if(condition: Any) -> RequiredIfRule:
        return RequiredIfRule(condition)

    @staticmethod
    def any_of(rule_sets: list[Any]) -> AnyOfRule:
        return AnyOfRule(rule_sets)

    @staticmethod
    def exclude_if(condition: Any) -> ExcludeIfRule:
        return ExcludeIfRule(condition)

    @staticmethod
    def prohibited_if(condition: Any) -> ProhibitedIfRule:
        return ProhibitedIfRule(condition)

    @staticmethod
    def dimensions() -> DimensionsRule:
        return DimensionsRule()


class Password:
    """``Password.min(8).letters().mixed_case().numbers().symbols()``"""

    def __init__(self, min_length: int = 8) -> None:
        self._min = min_length
        self._flags: set[str] = set()
        self._confirmed = False

    @classmethod
    def min(cls, length: int) -> "Password":
        return cls(length)

    @classmethod
    def default(cls) -> "Password":
        return cls(8)

    def letters(self) -> "Password":
        self._flags.add("letters")
        return self

    def mixed_case(self) -> "Password":
        self._flags.add("mixed")
        return self

    def numbers(self) -> "Password":
        self._flags.add("numbers")
        return self

    def symbols(self) -> "Password":
        self._flags.add("symbols")
        return self

    def validate(self, attribute: str, value: Any, fail: Callable[..., None], validator: Any = None) -> None:
        if not isinstance(value, str):
            return fail("The :attribute field must be a string.")
        if len(value) < self._min:
            fail(f"The :attribute field must be at least {self._min} characters.")
        if "letters" in self._flags and not re.search(r"[A-Za-z]", value):
            fail("The :attribute field must contain at least one letter.")
        if "mixed" in self._flags and not (re.search(r"[a-z]", value) and re.search(r"[A-Z]", value)):
            fail("The :attribute field must contain at least one uppercase and one lowercase letter.")
        if "numbers" in self._flags and not re.search(r"\d", value):
            fail("The :attribute field must contain at least one number.")
        if "symbols" in self._flags and not re.search(r"[^\w\s]", value):
            fail("The :attribute field must contain at least one symbol.")
