"""String helpers modelled on Laravel's ``Illuminate\\Support\\Str``."""

from __future__ import annotations

import fnmatch
import re
import secrets
import string
import uuid as _uuid
import unicodedata

_IRREGULAR = {"person": "people", "man": "men", "child": "children", "mouse": "mice", "goose": "geese", "foot": "feet", "tooth": "teeth"}
_UNCOUNTABLE = {"sheep", "fish", "series", "species", "money", "rice", "information", "equipment", "news"}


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
    def after(subject: str, search: str) -> str:
        return subject.split(search, 1)[1] if search and search in subject else subject
