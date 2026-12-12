"""Responses and helpers (json, redirect, back, response())."""

from __future__ import annotations

import datetime as _dt
import decimal
import enum
import json
import uuid
from collections import UserList
from typing import Any
from urllib.parse import quote

from starlette.responses import FileResponse as _FileResponse
from starlette.responses import HTMLResponse as _HTMLResponse
from starlette.responses import PlainTextResponse as _PlainTextResponse
from starlette.responses import RedirectResponse as _RedirectResponse
from starlette.responses import Response as _Response
from starlette.responses import StreamingResponse as _StreamingResponse

from kitsune.http.context import current_request


BaseResponse = _Response   # the class every response (ours and Starlette's) derives from; use it for isinstance checks


class _Fluent:
    """Laravel's response helpers: ``response.with_cookie(...)``, ``.with_header(...)``."""

    headers: Any

    def with_cookie(self, spec: Any) -> Any:
        spec.apply(self)
        return self

    def with_header(self, name: str, value: str) -> Any:
        self.headers[name] = value
        return self

    def with_headers(self, headers: dict[str, str]) -> Any:
        for k, v in headers.items():
            self.headers[k] = v
        return self


class Response(_Fluent, _Response):
    pass


class HTMLResponse(_Fluent, _HTMLResponse):
    pass


class PlainTextResponse(_Fluent, _PlainTextResponse):
    pass


class StreamingResponse(_Fluent, _StreamingResponse):
    pass


class FileResponse(_Fluent, _FileResponse):
    pass


class RedirectResponse(_Fluent, _RedirectResponse):
    pass


def json_default(o: Any) -> Any:
    """Serialise the types Python's json module can't: datetimes, models, collections, etc."""
    if isinstance(o, (_dt.datetime, _dt.date, _dt.time)):
        return o.isoformat()
    if isinstance(o, decimal.Decimal):
        return str(o)
    if isinstance(o, uuid.UUID):
        return str(o)
    if isinstance(o, enum.Enum):
        return o.value
    if isinstance(o, (set, frozenset, UserList)):  # UserList: Pyloquent's Collection
        return list(o)
    if isinstance(o, bytes):
        return o.decode("utf-8", "replace")
    if hasattr(o, "__json__"):
        return o.__json__()
    if hasattr(o, "to_list") and callable(o.to_list):  # pyloquent Collection
        return o.to_list()
    if hasattr(o, "to_dict") and callable(o.to_dict):  # pyloquent Model
        return o.to_dict()
    if hasattr(o, "model_dump"):
        return o.model_dump()
    if hasattr(o, "all") and callable(o.all) and hasattr(o, "__iter__"):
        return list(o.all())
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serialisable")


def dumps(data: Any, **kw: Any) -> str:
    return json.dumps(data, default=json_default, ensure_ascii=False, **kw)


class JsonResponse(Response):
    media_type = "application/json"

    def __init__(self, data: Any = None, status_code: int = 200, headers: dict[str, str] | None = None, pretty: bool = False) -> None:
        content = dumps(data, indent=2 if pretty else None, separators=None if pretty else (",", ":"))
        super().__init__(content, status_code, headers, "application/json")


class Redirect(RedirectResponse):
    """A redirect that can flash data to the session fluently: ``redirect('/x').with_('status', 'ok')``."""

    def __init__(self, url: str, status_code: int = 302, headers: dict[str, str] | None = None) -> None:
        super().__init__(quote(url, safe=":/%#?=@[]!$&'()*+,;"), status_code, headers)

    def with_(self, key: str | dict[str, Any], value: Any = None) -> "Redirect":
        req = current_request()
        if req is not None and req.has_session():
            for k, v in (key.items() if isinstance(key, dict) else [(key, value)]):
                req.session.flash(k, v)
        return self

    def with_errors(self, errors: Any, bag: str = "default") -> "Redirect":
        from kitsune.validation.message_bag import MessageBag

        req = current_request()
        if req is not None and req.has_session():
            messages = errors.errors if hasattr(errors, "errors") else errors
            mb = messages if isinstance(messages, MessageBag) else MessageBag(dict(messages))
            req.session.flash("errors", {bag: mb.to_dict()})
        return self

    def with_input(self, data: dict[str, Any] | None = None) -> "Redirect":
        req = current_request()
        if req is not None and req.has_session():
            payload = data if data is not None else req.all()
            payload = {k: v for k, v in payload.items() if k not in {"password", "password_confirmation", "_token"} and not hasattr(v, "filename")}
            req.session.flash("_old_input", payload)
        return self


def redirect(to: str | None = None, status: int = 302, headers: dict[str, str] | None = None) -> Redirect:
    return Redirect(to or "/", status, headers)


def redirect_route(name: str, params: dict[str, Any] | None = None, status: int = 302) -> Redirect:
    from kitsune.helpers import route

    return Redirect(route(name, params), status)


def back(status: int = 302, fallback: str = "/") -> Redirect:
    req = current_request()
    url = None
    if req is not None:
        url = req.headers.get("referer")
        if not url and req.has_session():
            url = req.session.get("_previous.url")
    return Redirect(url or fallback, status)


class ResponseFactory:
    """Backing for the ``response()`` helper."""

    def __call__(self, content: Any = "", status: int = 200, headers: dict[str, str] | None = None) -> Response:
        return self.make(content, status, headers)

    def make(self, content: Any = "", status: int = 200, headers: dict[str, str] | None = None) -> Response:
        if isinstance(content, (dict, list)):
            return JsonResponse(content, status, headers)
        if isinstance(content, (bytes, bytearray)):
            return Response(bytes(content), status, headers)
        return HTMLResponse(str(content), status, headers)

    def json(self, data: Any = None, status: int = 200, headers: dict[str, str] | None = None) -> JsonResponse:
        return JsonResponse(data if data is not None else {}, status, headers)

    def no_content(self, status: int = 204, headers: dict[str, str] | None = None) -> Response:
        return Response(b"", status, headers)

    def text(self, content: str, status: int = 200, headers: dict[str, str] | None = None) -> Response:
        return PlainTextResponse(content, status, headers)

    def download(self, path: str, name: str | None = None, headers: dict[str, str] | None = None) -> FileResponse:
        return FileResponse(path, filename=name, headers=headers)

    def stream(self, iterator: Any, status: int = 200, headers: dict[str, str] | None = None, media_type: str | None = None) -> StreamingResponse:
        return StreamingResponse(iterator, status, headers, media_type)

    def redirect_to(self, url: str, status: int = 302) -> Redirect:
        return redirect(url, status)


response = ResponseFactory()
