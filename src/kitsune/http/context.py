"""Per-request context (the 'current request') shared via contextvars."""

from __future__ import annotations

import contextvars
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from kitsune.http.request import Request

_current: contextvars.ContextVar[Optional["Request"]] = contextvars.ContextVar("kitsune_request", default=None)


def current_request() -> Optional["Request"]:
    return _current.get()


def set_current_request(request: Optional["Request"]) -> contextvars.Token:
    return _current.set(request)


def reset_current_request(token: contextvars.Token) -> None:
    _current.reset(token)
