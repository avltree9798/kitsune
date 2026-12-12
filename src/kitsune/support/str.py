"""String helpers modelled on Laravel's ``Illuminate\\Support\\Str``."""

from __future__ import annotations

import fnmatch
import re
import secrets
import string
import uuid as _uuid
from typing import Any
import unicodedata

_IRREGULAR = {"person": "people", "man": "men", "child": "children", "mouse": "mice", "goose": "geese", "foot": "feet", "tooth": "teeth"}
_UNCOUNTABLE = {"sheep", "fish", "series", "species", "money", "rice", "information", "equipment", "news"}


class Stringable:
    """Fluent strings: ``Str.of(" Hello World ").trim().slug().upper()``. Every method returns a new Stringable."""

    def __init__(self, value: Any = "") -> None:
        self._v = str(value)

    def __str__(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return f"Stringable({self._v!r})"

    def __eq__(self, other: object) -> bool:
        return self._v == str(other)

    def __hash__(self) -> int:
        return hash(self._v)

    def __len__(self) -> int:
        return len(self._v)

    def __json__(self) -> str:
        return self._v

    def to_string(self) -> str:
        return self._v

    def _new(self, value: Any) -> "Stringable":
        return Stringable(value)

    # conversions
    def upper(self) -> "Stringable": return self._new(self._v.upper())
    def lower(self) -> "Stringable": return self._new(self._v.lower())
    def title(self) -> "Stringable": return self._new(Str.title(self._v))
    def headline(self) -> "Stringable": return self._new(Str.headline(self._v))
    def camel(self) -> "Stringable": return self._new(Str.camel(self._v))
    def studly(self) -> "Stringable": return self._new(Str.studly(self._v))
    def snake(self, delimiter: str = "_") -> "Stringable": return self._new(Str.snake(self._v, delimiter))
    def kebab(self) -> "Stringable": return self._new(Str.kebab(self._v))
    def slug(self, separator: str = "-") -> "Stringable": return self._new(Str.slug(self._v, separator))
    def plural(self) -> "Stringable": return self._new(Str.plural(self._v))
    def singular(self) -> "Stringable": return self._new(Str.singular(self._v))
    def ucfirst(self) -> "Stringable": return self._new(self._v[:1].upper() + self._v[1:])
    def lcfirst(self) -> "Stringable": return self._new(self._v[:1].lower() + self._v[1:])
    def reverse(self) -> "Stringable": return self._new(self._v[::-1])
    def squish(self) -> "Stringable": return self._new(" ".join(self._v.split()))

    # trimming / padding / affixes
    def trim(self, chars: str | None = None) -> "Stringable": return self._new(self._v.strip(chars))
    def ltrim(self, chars: str | None = None) -> "Stringable": return self._new(self._v.lstrip(chars))
    def rtrim(self, chars: str | None = None) -> "Stringable": return self._new(self._v.rstrip(chars))
    def start(self, prefix: str) -> "Stringable": return self._new(Str.start(self._v, prefix))
    def finish(self, cap: str) -> "Stringable": return self._new(Str.finish(self._v, cap))
    def prepend(self, *parts: str) -> "Stringable": return self._new("".join(parts) + self._v)
    def append(self, *parts: str) -> "Stringable": return self._new(self._v + "".join(parts))
    def pad_left(self, n: int, ch: str = " ") -> "Stringable": return self._new(self._v.rjust(n, ch[:1] or " "))
    def pad_right(self, n: int, ch: str = " ") -> "Stringable": return self._new(self._v.ljust(n, ch[:1] or " "))
    def pad_both(self, n: int, ch: str = " ") -> "Stringable": return self._new(self._v.center(n, ch[:1] or " "))
    def repeat(self, times: int) -> "Stringable": return self._new(self._v * max(0, times))
    def wrap(self, before: str, after: str | None = None) -> "Stringable": return self._new(before + self._v + (before if after is None else after))

    # slicing
    def limit(self, n: int = 100, end: str = "...") -> "Stringable": return self._new(Str.limit(self._v, n, end))
    def words(self, count: int = 100, end: str = "...") -> "Stringable":
        parts = self._v.split()
        return self._new(self._v if len(parts) <= count else " ".join(parts[:count]) + end)
    def substr(self, start: int, length: int | None = None) -> "Stringable": return self._new(self._v[start:] if length is None else self._v[start:start + length])
    def after(self, search: str) -> "Stringable": return self._new(Str.after(self._v, search))
    def after_last(self, search: str) -> "Stringable": return self._new(self._v.rsplit(search, 1)[-1] if search and search in self._v else self._v)
    def before(self, search: str) -> "Stringable": return self._new(Str.before(self._v, search))
    def before_last(self, search: str) -> "Stringable": return self._new(self._v.rsplit(search, 1)[0] if search and search in self._v else self._v)
    def between(self, start: str, end: str) -> "Stringable": return self._new(Str.before(Str.after(self._v, start), end) if start in self._v else self._v)
    def take(self, n: int) -> "Stringable": return self._new(self._v[:n] if n >= 0 else self._v[n:])
    def basename(self) -> "Stringable": return self._new(self._v.rstrip("/").rsplit("/", 1)[-1])
    def dirname(self) -> "Stringable": return self._new(self._v.rstrip("/").rsplit("/", 1)[0] if "/" in self._v.rstrip("/") else ".")
    def mask(self, char: str, index: int, length: int | None = None) -> "Stringable":
        n = len(self._v)
        start = max(0, n + index) if index < 0 else min(index, n)
        end = n if length is None else min(n, start + length) if length >= 0 else max(start, n + length)
        return self._new(self._v[:start] + char[:1] * (end - start) + self._v[end:])

    # replacing
    def replace(self, search: str, replace: str, case_sensitive: bool = True) -> "Stringable":
        return self._new(self._v.replace(search, replace) if case_sensitive else re.sub(re.escape(search), lambda _m: replace, self._v, flags=re.I))
    def replace_first(self, search: str, replace: str) -> "Stringable": return self._new(self._v.replace(search, replace, 1))
    def replace_last(self, search: str, replace: str) -> "Stringable":
        head, sep, tail = self._v.rpartition(search)
        return self._new(head + replace + tail if sep else self._v)
    def replace_array(self, search: str, replacements: list[str]) -> "Stringable":
        parts = self._v.split(search)
        return self._new(parts[0] + "".join(str(r) + p for r, p in zip(replacements, parts[1:])) + search * (len(parts) - 1 - len(replacements)) if len(parts) > 1 else self._v)
    def remove(self, search: str | list[str]) -> "Stringable":
        out = self._v
        for item in ([search] if isinstance(search, str) else search):
            out = out.replace(item, "")
        return self._new(out)
    def swap(self, mapping: dict[str, str]) -> "Stringable":
        if not mapping:
            return self
        return self._new(re.sub("|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True)), lambda m: mapping[m.group(0)], self._v))
    def deduplicate(self, char: str = " ") -> "Stringable": return self._new(re.sub(f"(?:{re.escape(char)})+", lambda _m: char, self._v))
    def numbers(self) -> "Stringable": return self._new(re.sub(r"\D", "", self._v))

    # inspection
    def contains(self, *needles: str, ignore_case: bool = False) -> bool:
        hay = self._v.lower() if ignore_case else self._v
        return any((n.lower() if ignore_case else n) in hay for n in needles)
    def contains_all(self, *needles: str) -> bool: return all(n in self._v for n in needles)
    def starts_with(self, *needles: str) -> bool: return any(self._v.startswith(n) for n in needles)
    def ends_with(self, *needles: str) -> bool: return any(self._v.endswith(n) for n in needles)
    def is_empty(self) -> bool: return self._v == ""
    def is_not_empty(self) -> bool: return self._v != ""
    def is_(self, *patterns: str) -> bool: return Str.is_(list(patterns), self._v)
    def is_ascii(self) -> bool: return self._v.isascii()
    def is_json(self) -> bool: return Str.is_json(self._v)
    def is_uuid(self) -> bool: return Str.is_uuid(self._v)
    def is_ulid(self) -> bool: return Str.is_ulid(self._v)
    def test(self, pattern: str) -> bool: return re.search(pattern, self._v) is not None
    def match(self, pattern: str) -> "Stringable":
        m = re.search(pattern, self._v)
        return self._new(m.group(1) if m and m.groups() else (m.group(0) if m else ""))
    def match_all(self, pattern: str) -> list[str]: return [m if isinstance(m, str) else m[0] for m in re.findall(pattern, self._v)]
    def explode(self, delimiter: str, limit: int = -1) -> list[str]:
        """Split on ``delimiter`` into at most ``limit`` pieces (the last piece keeps the remainder, as in PHP)."""
        return self._v.split(delimiter, limit - 1 if limit > 0 else -1)
    def split(self, pattern: str) -> list[str]: return [p for p in re.split(pattern, self._v) if p != ""]
    def length(self) -> int: return len(self._v)
    def word_count(self) -> int: return len(self._v.split())

    # flow
    def pipe(self, fn: Any) -> "Stringable": return self._new(fn(self))
    def tap(self, fn: Any) -> "Stringable":
        fn(self)
        return self
    def when(self, condition: Any, then: Any, otherwise: Any = None) -> "Stringable":
        ok = condition(self) if callable(condition) else condition
        branch = then if ok else otherwise
        return self._new(branch(self)) if branch is not None else self
    def when_empty(self, fn: Any) -> "Stringable": return self._new(fn(self)) if self._v == "" else self
    def when_not_empty(self, fn: Any) -> "Stringable": return self._new(fn(self)) if self._v != "" else self


class Str:
    @staticmethod
    def snake(value: str, delimiter: str = "_") -> str:
        value = re.sub(r"[\s\-]+", delimiter, value.strip())
        value = re.sub(r"(.)([A-Z][a-z]+)", rf"\1{delimiter}\2", value)
        value = re.sub(r"([a-z0-9])([A-Z])", rf"\1{delimiter}\2", value)
        return value.lower()

    @staticmethod
    def kebab(value: str) -> str:
        return Str.snake(value, "-")

    @staticmethod
    def studly(value: str) -> str:
        return "".join(w[:1].upper() + w[1:] for w in re.split(r"[\s_\-]+", value) if w)

    @staticmethod
    def camel(value: str) -> str:
        s = Str.studly(value)
        return s[:1].lower() + s[1:]

    @staticmethod
    def title(value: str) -> str:
        return " ".join(w.capitalize() for w in re.split(r"\s+", value.strip()))

    @staticmethod
    def headline(value: str) -> str:
        return Str.title(Str.snake(value).replace("_", " "))

    @staticmethod
    def slug(value: str, separator: str = "-") -> str:
        value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
        value = re.sub(r"[^\w\s-]", "", value.lower())
        return re.sub(r"[\s_-]+", separator, value).strip(separator)

    @staticmethod
    def plural(word: str) -> str:
        low = word.lower()
        if low in _UNCOUNTABLE:
            return word
        if low in _IRREGULAR:
            return _IRREGULAR[low]
        if re.search(r"[^aeiou]y$", low):
            return word[:-1] + "ies"
        if re.search(r"(s|x|z|ch|sh)$", low):
            return word + "es"
        if low.endswith("fe"):
            return word[:-2] + "ves"
        return word + "s"

    @staticmethod
    def singular(word: str) -> str:
        low = word.lower()
        if low in _UNCOUNTABLE:
            return word
        for sing, plur in _IRREGULAR.items():
            if low == plur:
                return sing
        if low.endswith("ies") and len(low) > 3:
            return word[:-3] + "y"
        if re.search(r"(ss|us)$", low):
            return word
        if re.search(r"(s|x|z|ch|sh)es$", low):
            return word[:-2]
        if low.endswith("s"):
            return word[:-1]
        return word

    @staticmethod
    def limit(value: str, limit: int = 100, end: str = "...") -> str:
        return value if len(value) <= limit else value[:limit].rstrip() + end

    @staticmethod
    def random(length: int = 16) -> str:
        alphabet = string.ascii_letters + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(length))

    @staticmethod
    def uuid() -> str:
        return str(_uuid.uuid4())

    @staticmethod
    def is_(pattern: str | list[str], value: str) -> bool:
        patterns = [pattern] if isinstance(pattern, str) else pattern
        return any(p == value or fnmatch.fnmatchcase(value, p) for p in patterns)

    @staticmethod
    def start(value: str, prefix: str) -> str:
        return value if value.startswith(prefix) else prefix + value

    @staticmethod
    def finish(value: str, cap: str) -> str:
        return value if value.endswith(cap) else value + cap

    @staticmethod
    def before(subject: str, search: str) -> str:
        return subject.split(search, 1)[0] if search else subject

    @staticmethod
    def of(value: Any) -> "Stringable":
        return Stringable(value)

    @staticmethod
    def is_json(value: str) -> bool:
        import json

        try:
            json.loads(value)
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def is_uuid(value: str) -> bool:
        try:
            return str(_uuid.UUID(str(value))) == str(value).lower()
        except ValueError:
            return False

    @staticmethod
    def is_ulid(value: str) -> bool:
        return re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{25}", str(value)) is not None

    @staticmethod
    def ulid() -> str:
        import time

        alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
        stamp, rand = int(time.time() * 1000), secrets.randbits(80)
        value = (stamp << 80) | rand
        return "".join(alphabet[(value >> (5 * i)) & 31] for i in range(25, -1, -1))

    @staticmethod
    def password(length: int = 32, symbols: bool = True) -> str:
        chars = string.ascii_letters + string.digits + ("!@#$%^&*()-_=+[]{}" if symbols else "")
        return "".join(secrets.choice(chars) for _ in range(max(8, length)))

    @staticmethod
    def after(subject: str, search: str) -> str:
        return subject.split(search, 1)[1] if search and search in subject else subject
