"""Serve files from ``public/`` (what ``shokunin serve`` does for you; in production put a real web server in front)."""

from __future__ import annotations

import email.utils
import hashlib
import mimetypes
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

from kitsune.http.response import FileResponse, Response

Next = Callable[[Any], Awaitable[Response]]


class ServePublicFiles:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.root = Path(app.public_path()).resolve()

    def _resolve(self, url_path: str) -> Path | None:
        if "\x00" in url_path or any(part.startswith(".") for part in url_path.split("/") if part):
            return None                                           # no dotfiles (.env, .git, ...) and no null bytes
        candidate = (self.root / url_path.lstrip("/")).resolve()
        if self.root not in candidate.parents or not candidate.is_file():
            return None                                           # outside public/ (including via symlinks that escape) or not a file
        return candidate

    async def handle(self, request: Any, next: Next, *params: str) -> Response:
        if request.method not in ("GET", "HEAD") or request.url.path in ("", "/"):
            return await next(request)
        found = self._resolve(request.url.path)
        if found is None:
            return await next(request)
        stat = found.stat()
        etag = '"' + hashlib.md5(f"{stat.st_mtime_ns}-{stat.st_size}".encode()).hexdigest() + '"'          # noqa: S324 - cache validator only
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        response = FileResponse(found, media_type=mimetypes.guess_type(found.name)[0] or "application/octet-stream")
        response.headers["ETag"] = etag
        response.headers["Last-Modified"] = email.utils.formatdate(stat.st_mtime, usegmt=True)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
        return response
