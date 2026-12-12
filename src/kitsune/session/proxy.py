from __future__ import annotations

from typing import Any

from kitsune.http.context import current_request


class CurrentSession:
    """``Session`` facade root: forwards to the session store of the request being handled."""

    def __getattr__(self, name: str) -> Any:
        req = current_request()
        if req is None or not req.has_session():
            raise RuntimeError("There is no active session. Use it inside a request that passes through StartSession.")
        return getattr(req.session, name)
