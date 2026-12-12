"""The HTTP request. Built on Starlette's parser, with Laravel's ergonomics on top."""

from __future__ import annotations

import ipaddress
import json as _json
import re
from typing import TYPE_CHECKING, Any

from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException
from starlette.requests import Request as StarletteRequest

from kitsune.http.exceptions import HttpException
from kitsune.support.helpers import blank, data_get, data_has, data_set
from kitsune.support.str import Str

if TYPE_CHECKING:
    from kitsune.routing.route import Route

MAX_NESTING = 20
_BRACKET = re.compile(r"\[([^\]]*)\]")


async def _noop_receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _noop_send(message: dict) -> None:
    return None


def _assign_bracketed(target: dict, key: str, value: Any) -> None:
    """Turn ``a[b][]=1`` style keys into nested structures (bounded depth)."""
    if "[" not in key or not key.endswith("]"):
        target[key] = value
        return
    base = key[: key.index("[")]
    parts = _BRACKET.findall(key[key.index("["):])
    if not base or len(parts) > MAX_NESTING:
        target[key] = value
        return
    cur: Any = target
    path = [base] + parts
    for i, part in enumerate(path):
        last = i == len(path) - 1
        nxt = path[i + 1] if not last else None
        if part == "":
            if isinstance(cur, list):
                cur.append(value if last else ({} if nxt != "" else []))
                cur = cur[-1]
            continue
        if not isinstance(cur, dict):
            return
        if last:
            cur[part] = value
        else:
            default: Any = [] if nxt == "" else {}
            existing = cur.get(part)
            cur = existing if isinstance(existing, (dict, list)) else cur.setdefault(part, default)


class Request(StarletteRequest):
    def __init__(self, scope: dict, receive: Any = _noop_receive, send: Any = _noop_send) -> None:
        super().__init__(scope, receive, send)
        self._input: dict[str, Any] = {}
        self._files: dict[str, Any] = {}
        self._json_payload: Any = None
        self._route: "Route | None" = None
        self._route_params: dict[str, Any] = {}
        self._session: Any = None
        self._guards: dict[str, Any] = {}
        self._bound: dict[str, Any] = {}
        self._prepared: Any = None
        self._models_bound = False
        self._default_guard: str | None = None
        self._app: Any = scope.get("app")

    # -- construction -------------------------------------------------------------------------
    @classmethod
    async def capture(cls, scope: dict, receive: Any, send: Any = _noop_send) -> "Request":
        request = cls(scope, receive, send)
        await request.parse()
        return request

    async def parse(self) -> None:
        """Read and parse the body (JSON, urlencoded, multipart) and apply ``_method`` spoofing."""
        await self._parse_body()
        override = self._input.get("_method") or self.headers.get("x-http-method-override")
        if override and self.method == "POST" and str(override).upper() in {"PUT", "PATCH", "DELETE"}:
            self.scope["method"] = str(override).upper()

    @classmethod
    def create(cls, path: str = "/", method: str = "GET", query: str = "", headers: dict[str, str] | None = None) -> "Request":
        scope = {
            "type": "http", "method": method.upper(), "path": path, "raw_path": path.encode(),
            "query_string": query.encode(), "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
            "server": ("testserver", 80), "client": ("127.0.0.1", 50000), "scheme": "http", "root_path": "",
        }
        return cls(scope)

    async def _parse_body(self) -> None:
        ctype = self.headers.get("content-type", "").lower()
        if "json" in ctype:
            raw = await self.body()
            if raw.strip():
                try:
                    data = _json.loads(raw)
                except (ValueError, RecursionError):
                    data = None
                self._json_payload = data
                if isinstance(data, dict):
                    self._input = data
        elif ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            try:
                form = await self.form()
            except MultiPartException as exc:
                raise HttpException(400, f"Malformed form data: {exc.message}")
            for key, val in form.multi_items():
                if isinstance(val, UploadFile):
                    if val.filename:
                        _assign_bracketed(self._files, key, val)
                else:
                    _assign_bracketed(self._input, key, val)

    # -- input ----------------------------------------------------------------------------------
    def _query_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in self.query_params.multi_items():
            _assign_bracketed(out, k, v)
        return out

    def all(self, keys: list[str] | None = None) -> dict[str, Any]:
        data = {**self._query_dict(), **self._input, **self._files}
        if keys is None:
            return data
        return {k: data_get(data, k) for k in keys}

    def input(self, key: str | None = None, default: Any = None) -> Any:
        return data_get({**self._query_dict(), **self._input}, key, default)

    def query(self, key: str | None = None, default: Any = None) -> Any:
        return data_get(self._query_dict(), key, default)

    def post(self, key: str | None = None, default: Any = None) -> Any:
        return data_get(self._input, key, default)

    def only(self, *keys: str) -> dict[str, Any]:
        data = self.all()
        out: dict[str, Any] = {}
        for k in _flat(keys):
            if data_has(data, k):
                data_set(out, k, data_get(data, k))
        return out

    def except_(self, *keys: str) -> dict[str, Any]:
        data = dict(self.all())
        for k in _flat(keys):
            data.pop(k, None)
        return data

    def has(self, *keys: str) -> bool:
        data = self.all()
        return all(data_has(data, k) for k in _flat(keys))

    def has_any(self, *keys: str) -> bool:
        data = self.all()
        return any(data_has(data, k) for k in _flat(keys))

    def filled(self, *keys: str) -> bool:
        return all(not blank(self.input(k)) for k in _flat(keys))

    def missing(self, *keys: str) -> bool:
        return not self.has_any(*keys)

    def boolean(self, key: str, default: bool = False) -> bool:
        val = self.input(key, default)
        if isinstance(val, str):
            return val.strip().lower() in {"1", "true", "on", "yes"}
        return bool(val)

    def integer(self, key: str, default: int = 0) -> int:
        try:
            return int(self.input(key, default))
        except (TypeError, ValueError):
            return default

    def merge(self, data: dict[str, Any]) -> "Request":
        self._input.update(data)
        return self

    def replace(self, data: dict[str, Any]) -> "Request":
        self._input = dict(data)
        return self

    @property
    def json_payload(self) -> Any:
        """The decoded JSON body (any JSON type) or ``None``."""
        return self._json_payload

    def file(self, key: str, default: Any = None) -> Any:
        return data_get(self._files, key, default)

    def has_file(self, key: str) -> bool:
        return self.file(key) is not None

    def all_files(self) -> dict[str, Any]:
        return dict(self._files)

    # -- request info ----------------------------------------------------------------------------
    def header(self, key: str, default: Any = None) -> Any:
        return self.headers.get(key, default)

    def bearer_token(self) -> str | None:
        auth = self.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip() or None
        return None

    def cookie(self, key: str, default: Any = None) -> Any:
        return self.cookies.get(key, default)

    def ip(self) -> str | None:
        """The client address. ``X-Forwarded-For`` is honoured only from ``app.trusted_proxies``."""
        peer = self.client.host if self.client else None
        trusted = self._trusted_proxies()
        forwarded = self.headers.get("x-forwarded-for")
        if peer and forwarded and trusted and _in_networks(peer, trusted):
            for candidate in reversed([p.strip() for p in forwarded.split(",") if p.strip()]):
                if not _in_networks(candidate, trusted):
                    return candidate
        return peer

    def _trusted_proxies(self) -> list[Any]:
        if self._app is None:
            return []
        nets = []
        for entry in self._app.make("config").get("app.trusted_proxies", []) or []:
            try:
                nets.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                continue
        return nets

    def path(self) -> str:
        p = self.url.path.strip("/")
        return p or "/"

    def url_without_query(self) -> str:
        return str(self.url.replace(query="", fragment=""))

    def full_url(self) -> str:
        return str(self.url)

    def host(self) -> str:
        return self.headers.get("host", self.url.hostname or "")

    def secure(self) -> bool:
        return self.url.scheme == "https"

    def user_agent(self) -> str | None:
        return self.headers.get("user-agent")

    def is_method(self, method: str) -> bool:
        return self.method.upper() == method.upper()

    def is_(self, *patterns: str) -> bool:
        path = self.path()
        return any(Str.is_(p.strip("/") or "/", path) for p in _flat(patterns))

    def route_is(self, *patterns: str) -> bool:
        name = self._route.name_ if self._route else None
        return bool(name) and any(Str.is_(p, name) for p in _flat(patterns))  # type: ignore[arg-type]

    def is_json(self) -> bool:
        return "json" in self.headers.get("content-type", "").lower()

    def ajax(self) -> bool:
        return self.headers.get("x-requested-with", "").lower() == "xmlhttprequest"

    def wants_json(self) -> bool:
        first = self.headers.get("accept", "").split(",")[0].strip().lower()
        return "/json" in first or "+json" in first

    def expects_json(self) -> bool:
        """True for XHR, a JSON ``Accept`` header and JSON-bodied requests (a deliberate convenience over Laravel)."""
        return (self.ajax() and "text/html" not in self.headers.get("accept", "")) or self.wants_json() or self.is_json()

    # -- routing ------------------------------------------------------------------------------------
    def set_route(self, route: "Route", params: dict[str, Any]) -> None:
        self._route = route
        self._route_params = params

    def route(self, param: str | None = None, default: Any = None) -> Any:
        if param is None:
            return self._route
        return self._route_params.get(param, default)

    @property
    def route_params(self) -> dict[str, Any]:
        return self._route_params

    # -- session & auth ---------------------------------------------------------------------------------
    @property  # type: ignore[override]
    def session(self) -> Any:
        if self._session is None:
            raise RuntimeError("Session store not set on request. Is the StartSession middleware enabled for this route?")
        return self._session

    def has_session(self) -> bool:
        return self._session is not None

    def set_session(self, store: Any) -> None:
        self._session = store

    def old(self, key: str | None = None, default: Any = None) -> Any:
        if self._session is None:
            return default
        return data_get(self._session.get("_old_input", {}) or {}, key, default)

    async def user(self, guard: str | None = None) -> Any:
        return await self._app.make("auth").guard(guard).user()

    # -- validation ----------------------------------------------------------------------------------------
    async def validate(self, rules: dict[str, Any], messages: dict[str, str] | None = None, attributes: dict[str, str] | None = None) -> dict[str, Any]:
        from kitsune.validation.validator import Validator

        return await Validator(self.all(), rules, messages, attributes, app=self._app).validate()

    @property
    def app(self) -> Any:
        return self._app


def _in_networks(addr: str, networks: list[Any]) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in n for n in networks)


def _flat(items: Any) -> list[str]:
    out: list[str] = []
    for i in items:
        if isinstance(i, (list, tuple, set)):
            out.extend(_flat(i))
        else:
            out.append(i)
    return out
