"""``Uri``: build and modify URLs fluently (Laravel's ``Uri``)."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit


class Uri:
    def __init__(self, url: str = "") -> None:
        p = urlsplit(url)
        self.scheme, self.host, self._path, self.fragment = p.scheme, p.netloc, p.path, p.fragment
        self._query: dict[str, Any] = dict(parse_qsl(p.query, keep_blank_values=True))

    @classmethod
    def of(cls, url: str = "") -> "Uri":
        return cls(url)

    def with_scheme(self, scheme: str) -> "Uri":
        self.scheme = scheme
        return self

    def with_host(self, host: str) -> "Uri":
        self.host = host
        return self

    def with_path(self, path: str) -> "Uri":
        self._path = "/" + path.lstrip("/")
        return self

    def push_path(self, segment: str) -> "Uri":
        self._path = self._path.rstrip("/") + "/" + quote(segment.strip("/"), safe="/")
        return self

    def with_query(self, query: dict[str, Any]) -> "Uri":
        self._query.update({k: str(v) for k, v in query.items()})
        return self

    def replace_query(self, query: dict[str, Any]) -> "Uri":
        self._query = {k: str(v) for k, v in query.items()}
        return self

    def without_query(self, *keys: str) -> "Uri":
        for k in keys:
            self._query.pop(k, None)
        return self

    def with_fragment(self, fragment: str) -> "Uri":
        self.fragment = fragment.lstrip("#")
        return self

    def path(self) -> str:
        return self._path

    def query(self) -> dict[str, Any]:
        return dict(self._query)

    def __str__(self) -> str:
        return urlunsplit((self.scheme, self.host, self._path, urlencode(self._query, doseq=True), self.fragment))
