"""The validator: parses rule definitions, evaluates them and gathers messages."""

from __future__ import annotations

import inspect
from typing import Any

from starlette.datastructures import UploadFile

from kitsune.support.helpers import data_get
from kitsune.validation import rules as R
from kitsune.validation import rules_extra as RX
from kitsune.validation.exceptions import ValidationException
from kitsune.validation.message_bag import MessageBag
from kitsune.validation.messages import MESSAGES

MISSING = R.MISSING
_MARKERS = {"nullable", "sometimes", "bail"}


async def _maybe(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class Validator:
    def __init__(
        self,
        data: dict[str, Any],
        rules: dict[str, Any],
        messages: dict[str, str] | None = None,
        attributes: dict[str, str] | None = None,
        app: Any = None,
    ) -> None:
        self.data = data
        self.rules = rules
        self.custom_messages = messages or {}
        self.custom_attributes = attributes or {}
        self.app = app
        self._errors = MessageBag()
        self._ran = False
        self._validated_keys: list[str] = []
        self._excluded: set[str] = set()
        self._after: list[Any] = []

    # -- public API ----------------------------------------------------------------
    @classmethod
    def make(cls, data: dict, rules: dict, messages: dict | None = None, attributes: dict | None = None, app: Any = None) -> "Validator":
        return cls(data, rules, messages, attributes, app)

    def after(self, callback: Any) -> "Validator":
        self._after.append(callback)
        return self

    async def passes(self) -> bool:
        if not self._ran:
            await self._run()
        return self._errors.is_empty()

    async def fails(self) -> bool:
        return not await self.passes()

    def errors(self) -> MessageBag:
        return self._errors

    async def validate(self) -> dict[str, Any]:
        if await self.fails():
            raise ValidationException(self._errors)
        return self.validated()

    def validated(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in self._validated_keys:
            if key in self._excluded:
                continue
            val = data_get(self.data, key, MISSING)
            if val is not MISSING:
                _set_path(out, key.split("."), val)
        return out

    # -- helpers used by rules -------------------------------------------------------
    def get_value(self, key: str) -> Any:
        return data_get(self.data, key, MISSING)

    def plain_attribute(self, attr: str) -> str:
        return attr.split(".")[-1]

    def db(self, connection: str | None = None) -> Any:
        if self.app is not None and self.app.bound("db"):
            return self.app.make("db").connection(connection) if connection else self.app.make("db")
        from pyloquent.database import get_manager

        mgr = get_manager()
        return mgr if connection is None else mgr.connection(connection)

    def database(self) -> Any:
        """The application's DatabaseManager."""
        if self.app is None:
            raise RuntimeError("Database rules need the application: build the Validator with app=...")
        return self.app.make("db")

    def value_kind(self, attr: str, value: Any) -> str:
        """How size-based rules (min/max/between...) measure ``value``: numeric, file, array or string."""
        names = {n for n, _ in self._parsed.get(self._rule_key(attr), [])} if hasattr(self, "_parsed") else set()
        if isinstance(value, bool):
            return "string"
        if isinstance(value, (int, float)) or (names & {"numeric", "integer"} and R.is_numeric(value)):
            return "numeric"
        if isinstance(value, UploadFile):
            return "file"
        if isinstance(value, (list, dict)):
            return "array"
        return "string"

    # -- execution ----------------------------------------------------------------------
    async def _run(self) -> None:
        self._ran = True
        self._parsed: dict[str, list[tuple[str, Any]]] = {}
        self._patterns: dict[str, str] = {}
        for pattern, defs in self.rules.items():
            parsed = self._parse(defs)
            for attr in self._expand(pattern):
                self._parsed[attr] = parsed
                self._patterns[attr] = pattern
                if attr not in self._validated_keys:
                    self._validated_keys.append(attr)
        for attr, parsed in self._parsed.items():
            await self._validate_attribute(attr, parsed)
        for cb in self._after:
            await _maybe(cb(self))

    def _rule_key(self, attr: str) -> str:
        return attr

    def _expand(self, pattern: str) -> list[str]:
        if "*" not in pattern:
            return [pattern]
        results = [""]
        segments = pattern.split(".")
        current: list[tuple[str, Any]] = [("", self.data)]
        for seg in segments:
            nxt: list[tuple[str, Any]] = []
            for path, node in current:
                if seg == "*":
                    if isinstance(node, list):
                        nxt.extend((f"{path}.{i}".lstrip("."), item) for i, item in enumerate(node))
                    elif isinstance(node, dict):
                        nxt.extend((f"{path}.{k}".lstrip("."), item) for k, item in node.items())
                else:
                    child = node.get(seg, MISSING) if isinstance(node, dict) else (node[int(seg)] if isinstance(node, list) and seg.isdigit() and int(seg) < len(node) else MISSING)
                    nxt.append((f"{path}.{seg}".lstrip("."), child if child is not MISSING else {}))
            current = nxt
        return [p for p, _ in current] or results[:0]

    def _parse(self, defs: Any) -> list[tuple[str, Any]]:
        items: list[Any]
        if isinstance(defs, str):
            items = self._split_pipes(defs)
        elif isinstance(defs, (list, tuple)):
            items = list(defs)
        else:
            items = [defs]
        out: list[tuple[str, Any]] = []
        for item in items:
            if isinstance(item, str):
                name, _, rest = item.partition(":")
                name = name.strip()
                if not name:
                    continue
                if name in ("regex", "not_regex"):
                    params = [rest]
                else:
                    params = rest.split(",") if rest != "" else []
                out.append((name, params))
            else:
                out.append(("__object__", item))
        return out

    @staticmethod
    def _split_pipes(s: str) -> list[str]:
        parts: list[str] = []
        buf = ""
        for chunk in s.split("|"):
            if buf:
                buf += "|" + chunk
            else:
                buf = chunk
            if buf.startswith(("regex:", "not_regex:")) and not _balanced_regex(buf):
                continue
            parts.append(buf)
            buf = ""
        if buf:
            parts.append(buf)
        return [p for p in parts if p]

    async def _validate_attribute(self, attr: str, parsed: list[tuple[str, Any]]) -> None:
        names = {n for n, _ in parsed}
        value = self.get_value(attr)
        if "sometimes" in names and value is MISSING:
            return
        if "nullable" in names and (value is None or value is MISSING):
            if value is None or not names & R.IMPLICIT:
                return
        for name, params in parsed:                      # exclude* rules drop the attribute without failing
            if name in RX.EXCLUDERS and RX.EXCLUDERS[name](self, attr, params):
                self._excluded.add(attr)
                return
            if name == "__object__" and hasattr(params, "excludes") and await _maybe(params.excludes(self, attr)):
                self._excluded.add(attr)
                return
        bail = "bail" in names
        blank_str = isinstance(value, str) and value.strip() == ""
        for name, params in parsed:
            if name in _MARKERS:
                continue
            if name == "__object__":
                if (value is MISSING or blank_str) and not getattr(params, "implicit", False):
                    continue
                if not await self._run_object(attr, value, params):
                    if bail:
                        break
                continue
            fn = R.RULES.get(name)
            if fn is None:
                raise ValueError(f"Validation rule [{name}] does not exist.")
            implicit = name in R.IMPLICIT
            if not implicit and (value is MISSING or blank_str):
                continue
            ok = await _maybe(fn(self, attr, value, params))
            if not ok:
                self._errors.add(attr, self._message(attr, name, params, value))
                if bail:
                    break

    async def _run_object(self, attr: str, value: Any, obj: Any) -> bool:
        failures: list[str] = []

        def fail(message: str | None = None) -> None:
            failures.append(message or f"The {self._display(attr)} field is invalid.")

        if hasattr(obj, "validate"):
            await _maybe(obj.validate(attr, value, fail, self))
        elif hasattr(obj, "passes"):
            if not await _maybe(obj.passes(attr, value)):
                fail(obj.message() if hasattr(obj, "message") else None)
        elif callable(obj):
            await _maybe(obj(attr, value, fail))
        else:
            raise TypeError(f"Invalid validation rule: {obj!r}")
        for f in failures:
            self._errors.add(attr, f.replace(":attribute", self._display(attr)))
        return not failures

    # -- messages --------------------------------------------------------------------------
    def translator(self) -> Any:
        return self.app.make("translator") if self.app is not None and self.app.bound("translator") else None

    def _display(self, attr: str) -> str:
        pattern = self._patterns.get(attr, attr)
        if attr in self.custom_attributes:
            return self.custom_attributes[attr]
        if pattern in self.custom_attributes:
            return self.custom_attributes[pattern]
        t = self.translator()
        if t is not None and t.has(f"validation.attributes.{pattern}"):
            return t.get(f"validation.attributes.{pattern}")
        return attr.replace("_", " ")

    def _message(self, attr: str, rule: str, params: list[str], value: Any) -> str:
        pattern = self._patterns.get(attr, attr)
        template: str | None = None
        for key in (f"{attr}.{rule}", f"{pattern}.{rule}"):
            if key in self.custom_messages:
                template = self.custom_messages[key]
                break
        if template is None and rule in self.custom_messages:
            template = self.custom_messages[rule]
        t = self.translator()
        if template is None and t is not None:
            for key in (f"validation.custom.{attr}.{rule}", f"validation.custom.{pattern}.{rule}", f"validation.{rule}.{self.value_kind(attr, value)}", f"validation.{rule}"):
                if t.has(key):
                    template = t.get(key)
                    break
        if template is None:
            tpl = MESSAGES.get(rule, f"The :attribute field is invalid ({rule}).")
            if isinstance(tpl, dict):
                tpl = tpl[self.value_kind(attr, value)]
            template = tpl
        return self._replace(template, attr, rule, params)

    def _replace(self, template: str, attr: str, rule: str, params: list[str]) -> str:
        subs: dict[str, str] = {"attribute": self._display(attr)}
        if rule in ("min", "between", "digits_between"):
            subs["min"] = params[0]
            if len(params) > 1:
                subs["max"] = params[1]
        if rule == "max":
            subs["max"] = params[0]
        if rule == "size":
            subs["size"] = params[0]
        if rule in ("gt", "gte", "lt", "lte"):
            other = self.get_value(params[0])
            subs["value"] = params[0] if other is MISSING else str(self._display(params[0]))
        if rule == "digits":
            subs["digits"] = params[0]
        if rule in ("same", "different", "confirmed"):
            subs["other"] = self._display(params[0]) if params else f"{attr}_confirmation"
        if rule in ("required_if", "required_unless"):
            subs["other"] = self._display(params[0])
            subs["value"] = params[1] if len(params) > 1 else ""
            subs["values"] = ", ".join(params[1:])
        if rule.startswith("required_with"):
            subs["values"] = " / ".join(self._display(p) for p in params)
        if rule in ("in", "not_in", "starts_with", "ends_with", "mimes", "mimetypes", "extensions", "doesnt_start_with",
                    "doesnt_end_with", "doesnt_contain", "in_array_keys", "required_array_keys", "prohibited_unless",
                    "missing_unless", "present_unless"):
            subs["values"] = ", ".join(params[1:] if rule in ("prohibited_unless", "missing_unless", "present_unless") else params)
        if rule in ("accepted_if", "declined_if", "missing_if", "present_if", "prohibited_if", "missing_unless", "present_unless",
                    "prohibited_unless", "prohibited_if_accepted", "prohibited_if_declined", "required_if_accepted",
                    "required_if_declined", "in_array"):
            subs["other"] = self._display(params[0])
            subs["value"] = params[1] if len(params) > 1 else ""
        if rule == "prohibits":
            subs["other"] = ", ".join(self._display(x) for x in params)
        if rule in ("missing_with", "missing_with_all", "present_with", "present_with_all"):
            subs["values"] = " / ".join(self._display(x) for x in params)
        if rule == "decimal":
            subs["decimal"] = params[0] if len(params) < 2 else f"{params[0]}-{params[1]}"
        if rule == "encoding":
            subs["encoding"] = params[0] if params else "utf-8"
        if rule == "multiple_of":
            subs["value"] = params[0]
        if rule in ("max_digits",):
            subs["max"] = params[0]
        if rule in ("min_digits",):
            subs["min"] = params[0]
        if rule == "date_equals":
            subs["date"] = self._display(params[0]) if self.get_value(params[0]) is not MISSING else params[0]
        if rule == "date_format":
            subs["format"] = params[0]
        if rule in ("after", "before", "after_or_equal", "before_or_equal"):
            subs["date"] = self._display(params[0]) if self.get_value(params[0]) is not MISSING else params[0]
        out = template
        for k in sorted(subs, key=len, reverse=True):
            out = out.replace(f":{k}", subs[k])
        return out


def _set_path(target: Any, parts: list[str], value: Any) -> None:
    """Assign into nested dict/list structures, creating lists where the next segment is an index."""
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        nxt_is_index = not last and parts[i + 1].isdigit()
        if isinstance(target, list):
            idx = int(part)
            while len(target) <= idx:
                target.append(None)
            if last:
                target[idx] = value
            else:
                if target[idx] is None:
                    target[idx] = [] if nxt_is_index else {}
                target = target[idx]
        else:
            if last:
                target[part] = value
            else:
                if part not in target or target[part] is None:
                    target[part] = [] if nxt_is_index else {}
                target = target[part]


def _balanced_regex(s: str) -> bool:
    """Heuristic: a regex rule is complete once its delimiters close (or has no delimiter)."""
    body = s.split(":", 1)[1]
    if not body or body[0] not in "/#~":
        return True
    return body.count(body[0]) >= 2 and body.rfind(body[0]) > 0
