"""Built-in validation rules. Each rule is ``(validator, attribute, value, params) -> bool`` (sync or async)."""

from __future__ import annotations

import ipaddress
import json
import math
import re
import uuid as _uuid
from datetime import date, datetime, timedelta
from typing import Any, Callable

from starlette.datastructures import UploadFile

from kitsune.database.coerce import NotCoercible, coerce_for_column
from kitsune.support.helpers import data_get

MISSING = object()
RuleFn = Callable[..., Any]

RULES: dict[str, RuleFn] = {}
IMPLICIT: set[str] = set()
SIZE_RULES = {"min", "max", "size", "between", "gt", "gte", "lt", "lte"}


def rule(name: str, implicit: bool = False) -> Callable[[RuleFn], RuleFn]:
    def deco(fn: RuleFn) -> RuleFn:
        RULES[name] = fn
        if implicit:
            IMPLICIT.add(name)
        return fn
    return deco


def is_numeric(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return not (isinstance(v, float) and (math.isnan(v) or math.isinf(v)))
    if isinstance(v, str):
        try:
            f = float(v.strip())
            return not (math.isnan(f) or math.isinf(f)) and v.strip().lower() not in {"nan", "inf", "-inf", "infinity"}
        except ValueError:
            return False
    return False


def to_number(v: Any) -> float | int:
    if isinstance(v, (int, float)):
        return v
    f = float(str(v).strip())
    return int(f) if f.is_integer() and re.fullmatch(r"\s*-?\d+\s*", str(v)) else f


def to_datetime(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    if not isinstance(v, str):
        return None
    s = v.strip()
    low = s.lower()
    now = datetime.now()
    today = datetime(now.year, now.month, now.day)
    if low == "now":
        return now
    if low == "today":
        return today
    if low == "tomorrow":
        return today + timedelta(days=1)
    if low == "yesterday":
        return today - timedelta(days=1)
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


# -- presence ---------------------------------------------------------------------
def _is_filled(v: Any) -> bool:
    if v is MISSING or v is None:
        return False
    if isinstance(v, str):
        return v.strip() != ""
    if isinstance(v, (list, tuple, dict, set)):
        return len(v) > 0
    if isinstance(v, UploadFile):
        return bool(v.filename)
    return True


@rule("required", implicit=True)
def required(v, attr, value, p):
    return _is_filled(value)


@rule("present", implicit=True)
def present(v, attr, value, p):
    return value is not MISSING


@rule("filled", implicit=True)
def filled(v, attr, value, p):
    return value is MISSING or _is_filled(value)


@rule("accepted", implicit=True)
def accepted(v, attr, value, p):
    return value in ("yes", "on", "1", 1, True, "true")


@rule("declined", implicit=True)
def declined(v, attr, value, p):
    return value in ("no", "off", "0", 0, False, "false")


def _other(v, name):
    return v.get_value(name)


@rule("required_if", implicit=True)
def required_if(v, attr, value, p):
    other = _other(v, p[0])
    if any(str(other).lower() == str(x).lower() or (isinstance(other, bool) and str(other).lower() == x.lower()) for x in p[1:]):
        return _is_filled(value)
    return True


@rule("required_unless", implicit=True)
def required_unless(v, attr, value, p):
    other = _other(v, p[0])
    if any(str(other).lower() == str(x).lower() for x in p[1:]):
        return True
    return _is_filled(value)


@rule("required_with", implicit=True)
def required_with(v, attr, value, p):
    return _is_filled(value) if any(_is_filled(_other(v, f)) for f in p) else True


@rule("required_with_all", implicit=True)
def required_with_all(v, attr, value, p):
    return _is_filled(value) if all(_is_filled(_other(v, f)) for f in p) else True


@rule("required_without", implicit=True)
def required_without(v, attr, value, p):
    return _is_filled(value) if any(not _is_filled(_other(v, f)) for f in p) else True


@rule("required_without_all", implicit=True)
def required_without_all(v, attr, value, p):
    return _is_filled(value) if all(not _is_filled(_other(v, f)) for f in p) else True


@rule("prohibited", implicit=True)
def prohibited(v, attr, value, p):
    return not _is_filled(value)


# -- types ------------------------------------------------------------------------
@rule("string")
def string(v, attr, value, p):
    return isinstance(value, str)


@rule("integer")
def integer(v, attr, value, p):
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value) is not None)


@rule("numeric")
def numeric(v, attr, value, p):
    return is_numeric(value)


@rule("boolean")
def boolean(v, attr, value, p):
    return value in (True, False, 0, 1, "0", "1", "true", "false")


@rule("array")
def array(v, attr, value, p):
    if not isinstance(value, (list, dict)):
        return False
    return not p or (isinstance(value, dict) and set(value) <= set(p))


@rule("file")
def file_(v, attr, value, p):
    return isinstance(value, UploadFile)


# -- formats ------------------------------------------------------------------------
_EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")


_EMAIL_UNICODE = re.compile(r"^[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+$")


@rule("url")
def url(v, attr, value, p):
    return isinstance(value, str) and re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^\s/?#]+[^\s]*$", value) is not None


@rule("uuid")
def uuid_(v, attr, value, p):
    try:
        return isinstance(value, str) and str(_uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


@rule("ip")
def ip(v, attr, value, p):
    try:
        ipaddress.ip_address(str(value))
        return True
    except ValueError:
        return False


@rule("json")
def json_(v, attr, value, p):
    if not isinstance(value, str):
        return False
    try:
        json.loads(value)
        return True
    except ValueError:
        return False


@rule("alpha")
def alpha(v, attr, value, p):
    return isinstance(value, str) and value.isalpha()


@rule("alpha_num")
def alpha_num(v, attr, value, p):
    return isinstance(value, (str, int)) and str(value).isalnum()


@rule("alpha_dash")
def alpha_dash(v, attr, value, p):
    return isinstance(value, (str, int)) and re.fullmatch(r"[\w-]+", str(value)) is not None


@rule("lowercase")
def lowercase(v, attr, value, p):
    return isinstance(value, str) and value == value.lower()


@rule("uppercase")
def uppercase(v, attr, value, p):
    return isinstance(value, str) and value == value.upper()


def _compile_regex(pattern: str) -> re.Pattern[str]:
    flags = 0
    if len(pattern) > 1 and pattern[0] in "/#~" and pattern.rfind(pattern[0]) > 0:
        end = pattern.rfind(pattern[0])
        mods = pattern[end + 1:]
        pattern = pattern[1:end]
        flags |= re.I if "i" in mods else 0
        flags |= re.M if "m" in mods else 0
        flags |= re.S if "s" in mods else 0
    return re.compile(pattern, flags)


@rule("regex")
def regex(v, attr, value, p):
    return isinstance(value, (str, int, float)) and _compile_regex(",".join(p)).search(str(value)) is not None


@rule("not_regex")
def not_regex(v, attr, value, p):
    return isinstance(value, (str, int, float)) and _compile_regex(",".join(p)).search(str(value)) is None


@rule("starts_with")
def starts_with(v, attr, value, p):
    return isinstance(value, str) and any(value.startswith(x) for x in p)


@rule("ends_with")
def ends_with(v, attr, value, p):
    return isinstance(value, str) and any(value.endswith(x) for x in p)


@rule("in")
def in_(v, attr, value, p):
    if isinstance(value, list):
        return all(str(x) in p for x in value)
    return str(value) in p or (isinstance(value, bool) and str(int(value)) in p)


@rule("not_in")
def not_in(v, attr, value, p):
    return str(value) not in p


@rule("digits")
def digits(v, attr, value, p):
    s = str(value)
    return s.isdigit() and len(s) == int(p[0])


@rule("digits_between")
def digits_between(v, attr, value, p):
    s = str(value)
    return s.isdigit() and int(p[0]) <= len(s) <= int(p[1])


@rule("distinct")
def distinct(v, attr, value, p):
    # attr looks like items.2.name; compare with siblings sharing the wildcard position
    parts = attr.split(".")
    for i in range(len(parts) - 1, -1, -1):
        if parts[i].isdigit():
            prefix, suffix = ".".join(parts[:i]), ".".join(parts[i + 1:])
            siblings = data_get(v.data, prefix) or []
            items = siblings if isinstance(siblings, list) else list(siblings.values())
            vals = [data_get(it, suffix) if suffix else it for it in items]
            return vals.count(value) <= 1
    return True


# -- comparisons ----------------------------------------------------------------------
@rule("confirmed")
def confirmed(v, attr, value, p):
    other = p[0] if p else f"{attr}_confirmation"
    return value == v.get_value(other)


@rule("same")
def same(v, attr, value, p):
    return value == v.get_value(p[0])


@rule("different")
def different(v, attr, value, p):
    return value != v.get_value(p[0])


def _size_of(v, attr, value) -> float | int:
    kind = v.value_kind(attr, value)
    if kind == "numeric":
        return to_number(value)
    if kind == "file":
        return (value.size or 0) / 1024
    if kind == "array":
        return len(value)
    return len(str(value))


def _cmp_target(v, p0):
    """For gt/gte/lt/lte: another field's size or a literal number."""
    other = v.get_value(p0)
    if other is not MISSING and other is not None:
        return other, True
    return p0, False


def _compare(op):
    def fn(v, attr, value, p):
        other, is_field = _cmp_target(v, p[0])
        left = _size_of(v, attr, value)
        right = _size_of(v, attr, other) if is_field else float(p[0])
        return op(left, right)
    return fn


import operator as _op  # noqa: E402

for _n, _o in (("gt", _op.gt), ("gte", _op.ge), ("lt", _op.lt), ("lte", _op.le)):
    RULES[_n] = _compare(_o)


@rule("min")
def min_(v, attr, value, p):
    return _size_of(v, attr, value) >= float(p[0])


@rule("max")
def max_(v, attr, value, p):
    return _size_of(v, attr, value) <= float(p[0])


@rule("size")
def size(v, attr, value, p):
    return _size_of(v, attr, value) == float(p[0])


@rule("between")
def between(v, attr, value, p):
    return float(p[0]) <= _size_of(v, attr, value) <= float(p[1])


# -- dates ------------------------------------------------------------------------------
@rule("date")
def date_(v, attr, value, p):
    return to_datetime(value) is not None


@rule("date_format")
def date_format(v, attr, value, p):
    try:
        datetime.strptime(str(value), p[0])
        return True
    except ValueError:
        return False


def _date_cmp(op):
    def fn(v, attr, value, p):
        left = to_datetime(value)
        other = v.get_value(p[0])
        right = to_datetime(other if other is not MISSING else p[0])
        return left is not None and right is not None and op(left, right)
    return fn


for _n, _o in (("after", _op.gt), ("after_or_equal", _op.ge), ("before", _op.lt), ("before_or_equal", _op.le)):
    RULES[_n] = _date_cmp(_o)


# -- database -------------------------------------------------------------------------------------------
def _split_table(spec: str) -> tuple[str | None, str]:
    if "." in spec:
        conn, table = spec.split(".", 1)
        return conn, table
    return None, spec


async def _typed(v: Any, table: str, column: str, value: Any) -> Any:
    """``value`` coerced to the column's type, or raise NotCoercible (it cannot match any row)."""
    return await coerce_for_column(v.database(), table, column, value)


@rule("unique")
async def unique(v, attr, value, p):
    conn, table = _split_table(p[0])
    column = p[1] if len(p) > 1 and p[1] not in ("", "NULL") else v.plain_attribute(attr)
    try:
        typed = await _typed(v, table, column, value)
    except NotCoercible:
        return True                      # cannot collide with an existing value
    q = v.db(conn).table(table).where(column, typed)
    if len(p) > 2 and p[2] not in ("", "NULL"):
        id_col = p[3] if len(p) > 3 and p[3] else "id"
        try:
            q = q.where(id_col, "!=", await _typed(v, table, id_col, p[2]))
        except NotCoercible:
            pass
    for i in range(4, len(p) - 1, 2):
        q = q.where(p[i], p[i + 1])
    return await q.count() == 0


@rule("exists")
async def exists(v, attr, value, p):
    conn, table = _split_table(p[0])
    column = p[1] if len(p) > 1 and p[1] not in ("", "NULL") else v.plain_attribute(attr)
    q = v.db(conn).table(table)
    try:
        if isinstance(value, list):
            uniq = list(dict.fromkeys([await _typed(v, table, column, x) for x in value]))
            return await q.where_in(column, uniq).count() == len(uniq)
        return await q.where(column, await _typed(v, table, column, value)).count() > 0
    except NotCoercible:
        return False
