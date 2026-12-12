"""Translation (Laravel's ``Lang`` / ``__()``): JSON files, replacements, pluralisation, per-request locale."""

from __future__ import annotations

import contextvars
import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_locale: contextvars.ContextVar[str | None] = contextvars.ContextVar("kitsune_locale", default=None)
_SAFE_LOCALE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$")

# Plural forms per language: index selection for "form0|form1|form2".
_ONE_FORM = {"ja", "zh", "ko", "vi", "th", "id", "ms", "tr_"}
_FRENCH = {"fr", "pt_br", "hy"}                    # 0 and 1 are singular
_SLAVIC = {"ru", "uk", "be", "sr", "hr", "bs"}      # 3 forms: 1 / 2-4 / other
_POLISH = {"pl"}
_CZECH = {"cs", "sk"}
_ARABIC = {"ar"}


def plural_index(locale: str, n: float) -> int:
    """Which ``|``-separated form applies to ``n`` in ``locale``."""
    lang = locale.lower().replace("-", "_")
    base = lang.split("_")[0]
    n = abs(n)
    if base in _ONE_FORM:
        return 0
    if lang in _FRENCH or base == "fr":
        return 0 if n < 2 else 1
    if base in _SLAVIC:
        if n % 10 == 1 and n % 100 != 11:
            return 0
        return 1 if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else 2
    if base in _POLISH:
        if n == 1:
            return 0
        return 1 if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else 2
    if base in _CZECH:
        return 0 if n == 1 else 1 if 2 <= n <= 4 else 2
    if base in _ARABIC:
        if n == 0:
            return 0
        if n == 1:
            return 1
        if n == 2:
            return 2
        return 3 if 3 <= n % 100 <= 10 else 4 if n % 100 >= 11 else 5
    return 0 if n == 1 else 1                           # English and most European languages


def _flatten(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in data.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "."))
        else:
            out[key] = str(v)
    return out


class Translator:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._loaded: dict[str, dict[str, str]] = {}
        self._namespaces: dict[str, str] = {}

    # -- configuration ---------------------------------------------------------------------------------------------------
    @property
    def lang_path(self) -> Path:
        return Path(self.app.resolve_path(self.app.make("config").get("app.lang_path", "lang")))

    def add_namespace(self, namespace: str, path: str) -> None:
        """Package translations: ``add_namespace("blog", "/pkg/lang")`` then ``__("blog::messages.title")``."""
        self._namespaces[namespace] = path
        self._loaded.clear()

    def flush(self) -> None:
        self._loaded.clear()

    def locale(self) -> str:
        return _locale.get() or self.app.make("config").get("app.locale", "en")

    def fallback_locale(self) -> str:
        return self.app.make("config").get("app.fallback_locale", "en")

    def set_locale(self, locale: str) -> None:
        """Set the locale for the *current* request/task only (a context variable, never global state)."""
        if not _SAFE_LOCALE.match(locale or ""):
            raise ValueError(f"Invalid locale [{locale}].")
        _locale.set(locale)

    @contextmanager
    def with_locale(self, locale: str) -> Iterator[None]:
        if not _SAFE_LOCALE.match(locale or ""):
            raise ValueError(f"Invalid locale [{locale}].")
        token = _locale.set(locale)
        try:
            yield
        finally:
            _locale.reset(token)

    def is_locale(self, locale: str) -> bool:
        return self.locale() == locale

    # -- loading -----------------------------------------------------------------------------------------------------------
    def _load_dir(self, base: Path, locale: str, prefix: str = "") -> dict[str, str]:
        out: dict[str, str] = {}
        flat = base / f"{locale}.json"
        if flat.is_file():
            out.update({prefix + k: v for k, v in _flatten(json.loads(flat.read_text(encoding="utf-8"))).items()})
        group_dir = base / locale
        if group_dir.is_dir():
            for f in sorted(group_dir.glob("*.json")):
                out.update({f"{prefix}{f.stem}.{k}": v for k, v in _flatten(json.loads(f.read_text(encoding="utf-8"))).items()})
        return out

    def _messages(self, locale: str) -> dict[str, str]:
        if not _SAFE_LOCALE.match(locale):
            return {}                                  # a locale name never reaches the filesystem unless it is well-formed
        if locale not in self._loaded:
            merged = self._load_dir(self.lang_path, locale)
            for ns, path in self._namespaces.items():
                merged.update(self._load_dir(Path(path), locale, f"{ns}::"))
            self._loaded[locale] = merged
        return self._loaded[locale]

    # -- lookup --------------------------------------------------------------------------------------------------------------
    def has(self, key: str, locale: str | None = None, fallback: bool = True) -> bool:
        locales = [locale or self.locale()] + ([self.fallback_locale()] if fallback else [])
        return any(key in self._messages(loc) for loc in locales)

    def get(self, key: str, replace: dict[str, Any] | None = None, locale: str | None = None, fallback: bool = True) -> str:
        locales = [locale or self.locale()] + ([self.fallback_locale()] if fallback else [])
        for loc in locales:
            line = self._messages(loc).get(key)
            if line is not None:
                return self._replace(line, replace)
        return self._replace(key, replace)               # untranslated: the key itself (usually the English text)

    trans = get

    @staticmethod
    def _replace(line: str, replace: dict[str, Any] | None) -> str:
        if not replace:
            return line
        for name in sorted(replace, key=len, reverse=True):
            value = str(replace[name])
            line = line.replace(f":{name.upper()}", value.upper()).replace(f":{name[:1].upper()}{name[1:]}", value[:1].upper() + value[1:])
            line = line.replace(f":{name}", value)
        return line

    # -- pluralisation --------------------------------------------------------------------------------------------------------------
    def choice(self, key: str, number: float | list[Any] | int, replace: dict[str, Any] | None = None, locale: str | None = None) -> str:
        count = len(number) if isinstance(number, (list, tuple, set)) else number
        loc = locale or self.locale()
        line = self.get(key, None, loc)
        return self._replace(self.select(line, count, loc), {"count": count, **(replace or {})})

    trans_choice = choice

    @staticmethod
    def select(line: str, number: float, locale: str) -> str:
        """Pick a form from ``"{0} none|{1} one|[2,*] many"`` (explicit) or ``"one|many"`` (language rules)."""
        segments = line.split("|")
        explicit = re.compile(r"^(?:\{(\d+(?:\.\d+)?)\}|\[(\d+|\*)\s*,\s*(\d+|\*)\])\s*(.*)$", re.S)
        plain: list[str] = []
        texts: list[str] = []                           # every segment with its condition prefix removed
        for seg in segments:
            m = explicit.match(seg.strip())
            texts.append(m.group(4) if m else seg.strip())
            if m:
                exact, lo, hi, text = m.groups()
                if exact is not None and float(exact) == number:
                    return text
                if lo is not None and (lo == "*" or number >= float(lo)) and (hi == "*" or number <= float(hi)):
                    return text
            else:
                plain.append(seg.strip())
        if not plain:
            return texts[-1]
        return plain[min(plural_index(locale, number), len(plain) - 1)]

    def negotiate(self, header: str | None, available: list[str]) -> str | None:
        """Best ``Accept-Language`` match from ``available`` (exact, then language-only), honouring q-values."""
        if not header or len(header) > 500:
            return None
        ranked: list[tuple[float, str]] = []
        for part in header.split(",")[:20]:
            tag, _, q = part.strip().partition(";q=")
            try:
                ranked.append((float(q) if q else 1.0, tag.strip()))
            except ValueError:
                continue
        lower = {a.lower().replace("_", "-"): a for a in available}
        for _, tag in sorted(ranked, key=lambda x: -x[0]):
            norm = tag.lower().replace("_", "-")
            if norm in lower:
                return lower[norm]
            if norm.split("-")[0] in lower:
                return lower[norm.split("-")[0]]
        return None
