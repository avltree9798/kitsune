"""Global helper functions: ``route()``, ``config()``, ``view()``, ``auth()``, ... (Laravel's ``helpers.php``)."""

from __future__ import annotations

import datetime as _dt
from typing import Any

from kitsune.http.context import current_request
from kitsune.http.exceptions import abort, abort_if, abort_unless  # noqa: F401
from kitsune.http.response import back, redirect, redirect_route, response  # noqa: F401
from kitsune.support.helpers import blank, data_get, env, filled, tap, value  # noqa: F401
from kitsune.view.factory import view  # noqa: F401


def app(abstract: Any = None, **params: Any) -> Any:
    from kitsune.foundation.application import Application

    a = Application.get_instance()
    return a if abstract is None else a.make(abstract, **params)


def config(key: str | dict[str, Any] | None = None, default: Any = None) -> Any:
    repo = app("config")
    if isinstance(key, dict):
        repo.set(key)
        return None
    return repo if key is None else repo.get(key, default)


def route(name: str, params: dict[str, Any] | None = None, absolute: bool = False, **kw: Any) -> str:
    return app("url").route(name, {**(params or {}), **kw}, absolute)


def url(path: str = "") -> str:
    return app("url").to(path)


def asset(path: str) -> str:
    return app("url").asset(path)


def request() -> Any:
    return current_request()


def session(key: str | None = None, default: Any = None) -> Any:
    req = current_request()
    if req is None or not req.has_session():
        return default if key is not None else None
    return req.session if key is None else req.session.get(key, default)


def auth(guard: str | None = None) -> Any:
    return app("auth").guard(guard)


def cache() -> Any:
    return app("cache")


def old(key: str | None = None, default: Any = None) -> Any:
    req = current_request()
    return req.old(key, default) if req is not None else default


def csrf_token() -> str:
    req = current_request()
    return req.session.token() if req is not None and req.has_session() else ""


def now() -> _dt.datetime:
    return _dt.datetime.now()


def today() -> _dt.datetime:
    n = _dt.datetime.now()
    return _dt.datetime(n.year, n.month, n.day)


def bcrypt(plain: str, **options: Any) -> str:
    return app("hash").make(plain, **options)


def logger(message: str | None = None, context: dict[str, Any] | None = None) -> Any:
    log = app("log")
    if message is None:
        return log
    log.debug(message, context)
    return None


async def event(evt: Any, *payload: Any) -> list[Any]:
    return await app("events").dispatch(evt, *payload)


def trans(key: str, replace: dict[str, Any] | None = None, locale: str | None = None) -> str:
    return app("translator").get(key, replace, locale)


__ = trans


def trans_choice(key: str, number: Any, replace: dict[str, Any] | None = None, locale: str | None = None) -> str:
    return app("translator").choice(key, number, replace, locale)


def collect(items: Any = None) -> Any:
    from pyloquent import Collection

    return Collection(list(items or []))


def base_path(*p: str) -> str:
    return app().base_path(*p)


def storage_path(*p: str) -> str:
    return app().storage_path(*p)


def database_path(*p: str) -> str:
    return app().database_path(*p)


def resource_path(*p: str) -> str:
    return app().resource_path(*p)


__all__ = [
    "abort", "abort_if", "abort_unless", "app", "asset", "auth", "back", "base_path", "bcrypt", "blank", "cache", "collect", "config",
    "__", "csrf_token", "data_get", "database_path", "env", "event", "filled", "logger", "now", "old", "redirect", "redirect_route", "request",
    "resource_path", "response", "route", "session", "storage_path", "tap", "today", "trans", "trans_choice", "url", "value", "view",
]
