"""A single route: URI pattern, verbs, action and metadata."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlencode

_PARAM = re.compile(r"\{(\w+)(\?)?(?::(\w+))?\}")


class Route:
    def __init__(self, methods: list[str], uri: str, action: Any) -> None:
        methods = [m.upper() for m in methods]
        if "GET" in methods and "HEAD" not in methods:
            methods.append("HEAD")
        self.methods = methods
        self.uri = "/" + uri.strip("/") if uri.strip("/") else "/"
        self.action = action
        self.name_: str | None = None
        self.name_prefix: str = ""
        self.middleware_list: list[Any] = []
        self.excluded_middleware: list[Any] = []
        self.wheres: dict[str, str] = {}
        self.defaults: dict[str, Any] = {}
        self.controller_name: str | None = None  # method-name string when group controller is set
        self.group_controller: Any = None
        self._regex: re.Pattern[str] | None = None

    # -- fluent configuration --------------------------------------------------------
    def name(self, name: str) -> "Route":
        self.name_ = self.name_prefix + name
        return self

    def middleware(self, *middleware: Any) -> "Route":
        for m in middleware:
            self.middleware_list.extend(m if isinstance(m, (list, tuple)) else [m])
        return self

    def without_middleware(self, *middleware: Any) -> "Route":
        self.excluded_middleware.extend(middleware)
        return self

    def where(self, name: str | dict[str, str], pattern: str | None = None) -> "Route":
        for k, v in (name.items() if isinstance(name, dict) else [(name, pattern)]):
            self.wheres[k] = v  # type: ignore[assignment]
        self._regex = None
        return self

    def where_number(self, *names: str) -> "Route":
        return self.where({n: r"[0-9]+" for n in names})

    def where_alpha(self, *names: str) -> "Route":
        return self.where({n: r"[a-zA-Z]+" for n in names})

    def where_alpha_numeric(self, *names: str) -> "Route":
        return self.where({n: r"[a-zA-Z0-9]+" for n in names})

    def where_uuid(self, *names: str) -> "Route":
        return self.where({n: r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}" for n in names})

    def where_in(self, name: str, values: list[str]) -> "Route":
        return self.where(name, "|".join(re.escape(v) for v in values))

    def default(self, name: str, value: Any) -> "Route":
        self.defaults[name] = value
        return self

    # -- parameters -----------------------------------------------------------------------
    @property
    def parameter_names(self) -> list[str]:
        return [m.group(1) for m in _PARAM.finditer(self.uri)]

    @property
    def binding_fields(self) -> dict[str, str]:
        return {m.group(1): m.group(3) for m in _PARAM.finditer(self.uri) if m.group(3)}

    def compile(self) -> re.Pattern[str]:
        if self._regex is not None:
            return self._regex
        pattern = ""
        pos = 0
        for m in _PARAM.finditer(self.uri):
            literal = self.uri[pos:m.start()]
            name, optional = m.group(1), bool(m.group(2))
            sub = self.wheres.get(name, r"[^/]+")
            if optional:
                if literal.endswith("/"):
                    pattern += re.escape(literal[:-1]) + f"(?:/(?P<{name}>{sub}))?"
                else:
                    pattern += re.escape(literal) + f"(?P<{name}>{sub})?"
            else:
                pattern += re.escape(literal) + f"(?P<{name}>{sub})"
            pos = m.end()
        pattern += re.escape(self.uri[pos:])
        self._regex = re.compile(pattern)
        return self._regex

    def match(self, path: str) -> dict[str, Any] | None:
        path = "/" + path.strip("/") if path.strip("/") else "/"
        m = self.compile().fullmatch(path)
        if not m:
            return None
        params: dict[str, Any] = {}
        for name in self.parameter_names:
            val = m.group(name)
            params[name] = val if val is not None else self.defaults.get(name)
        return params

    def url(self, params: dict[str, Any] | None = None) -> str:
        params = dict(params or {})
        used: set[str] = set()

        def fill(m: re.Match[str]) -> str:
            name, optional = m.group(1), bool(m.group(2))
            if name in params and params[name] is not None:
                used.add(name)
                v = params[name]
                if hasattr(v, "get_route_key"):
                    v = v.get_route_key()
                elif hasattr(v, "get_key"):
                    v = v.get_key()
                catch_all = name in self.wheres and self.wheres[name] in (".*", ".+")
                return quote(str(v), safe="/" if catch_all else "")        # a catch-all segment may contain slashes
            if name in self.defaults:
                return quote(str(self.defaults[name]), safe="")
            if optional:
                return ""
            raise ValueError(f"Missing required parameter [{name}] for route [{self.name_ or self.uri}].")

        uri = _PARAM.sub(fill, self.uri)
        uri = re.sub(r"/+$", "", uri) or "/"
        extra = {k: v for k, v in params.items() if k not in used and v is not None}
        return uri + ("?" + urlencode(extra, doseq=True) if extra else "")

    def __repr__(self) -> str:
        return f"<Route {'|'.join(self.methods)} {self.uri}>"
