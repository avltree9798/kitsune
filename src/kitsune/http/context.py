"""Per-request context (the 'current request') shared via contextvars."""

from __future__ import annotations

import contextvars
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    from kitsune.http.request import Request

_current: contextvars.ContextVar[Optional["Request"]] = contextvars.ContextVar("kitsune_request", default=None)


def current_request() -> Optional["Request"]:
    return _current.get()


def set_current_request(request: Optional["Request"]) -> contextvars.Token:
    return _current.set(request)


def reset_current_request(token: contextvars.Token) -> None:
    _current.reset(token)


def defer(callback: "Callable[[], Any]") -> None:
    """Run ``callback`` after the response has been sent to the client (``await``-able callbacks are fine)."""
    request = current_request()
    if request is None:
        raise RuntimeError("defer() can only be used while handling a request.")
    request.state.deferred = [*getattr(request.state, "deferred", []), callback]
