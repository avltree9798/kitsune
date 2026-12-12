"""Object-store and remote-filesystem disks share one implementation of the ``Storage`` API; a driver only supplies a few primitives."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import secrets
from typing import Any, BinaryIO

from kitsune.http.response import Response
from kitsune.storage.disk import PathTraversalError, _bytes


class RemoteDisk:
    """Subclasses implement ``_read``, ``_write``, ``_stat``, ``_remove``, ``_copy_object``, ``_list`` and (optionally) ``_url`` / ``_temporary_url``."""

    def __init__(self, name: str, app: Any = None, root: str = "", url: str | None = None, visibility: str = "private") -> None:
        self.name, self.app, self.base_url, self.visibility = name, app, url, visibility
        self.prefix = self._clean(root) if root else ""

    # -- primitives a driver supplies ------------------------------------------------------------------------------------------
    async def _read(self, key: str) -> bytes:
        raise NotImplementedError

    async def _write(self, key: str, data: bytes, content_type: str | None) -> None:
        raise NotImplementedError

    async def _stat(self, key: str) -> dict[str, Any] | None:
        """``{"size": int, "mtime": float, "mime": str | None}`` or ``None`` when the object does not exist."""
        raise NotImplementedError

    async def _remove(self, key: str) -> None:
        raise NotImplementedError

    async def _copy_object(self, source: str, target: str) -> None:
        raise NotImplementedError

    async def _list(self, prefix: str, recursive: bool) -> tuple[list[str], list[str]]:
        """``(file keys, directory keys)`` under ``prefix`` (keys relative to the bucket/root, directories without a trailing slash)."""
        raise NotImplementedError

    # -- path safety ---------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _clean(path: str) -> str:
        if "\x00" in path:
            raise PathTraversalError("Null byte in path.")
        parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
        if ".." in parts:
            raise PathTraversalError(f"Path [{path}] escapes the disk root.")
        return "/".join(parts)

    def path(self, relative: str) -> str:
        cleaned = self._clean(relative)
        return f"{self.prefix}/{cleaned}".strip("/") if self.prefix else cleaned

    def _rel(self, key: str) -> str:
        return key[len(self.prefix) + 1:] if self.prefix and key.startswith(self.prefix + "/") else key

    # -- reading -------------------------------------------------------------------------------------------------------------------
    async def exists(self, path: str) -> bool:
        return await self._stat(self.path(path)) is not None

    async def missing(self, path: str) -> bool:
        return not await self.exists(path)

    async def get(self, path: str) -> bytes:
        return await self._read(self.path(path))

    async def get_text(self, path: str, encoding: str = "utf-8") -> str:
        return (await self.get(path)).decode(encoding)

    async def _require(self, path: str) -> dict[str, Any]:
        info = await self._stat(self.path(path))
        if info is None:
            raise FileNotFoundError(f"Unable to find a file at path [{path}].")
        return info

    async def size(self, path: str) -> int:
        return int((await self._require(path))["size"])

    async def last_modified(self, path: str) -> float:
        return float((await self._require(path))["mtime"])

    async def mime_type(self, path: str) -> str:
        info = await self._require(path)
        guessed = mimetypes.guess_type(path)[0]
        mime = info.get("mime")
        if mime and mime != "binary/octet-stream" and mime != "application/octet-stream":
            return mime
        return guessed or "application/octet-stream"

    # -- writing -------------------------------------------------------------------------------------------------------------------
    async def put(self, path: str, contents: bytes | str | BinaryIO | Any) -> str:
        data = await _bytes(contents)
        await self._write(self.path(path), data, mimetypes.guess_type(path)[0])
        return path

    async def put_file(self, directory: str, upload: Any, name: str | None = None) -> str:
        data = await _bytes(upload)
        ext = os.path.splitext(os.path.basename((getattr(upload, "filename", "") or "").replace("\\", "/")))[1].lower()
        ext = ext if ext.isascii() and ext[1:].isalnum() and len(ext) <= 11 else ""
        filename = name or hashlib.sha1(data + secrets.token_bytes(8)).hexdigest()[:40] + ext
        return await self.put(f"{directory.strip('/')}/{filename}".lstrip("/"), data)

    put_file_as = put_file

    async def append(self, path: str, data: bytes | str) -> None:
        existing = await self.get(path) if await self.exists(path) else b""
        await self.put(path, existing + await _bytes(data))

    async def prepend(self, path: str, data: bytes | str) -> None:
        existing = await self.get(path) if await self.exists(path) else b""
        await self.put(path, await _bytes(data) + existing)

    async def copy(self, source: str, target: str) -> bool:
        await self._require(source)
        await self._copy_object(self.path(source), self.path(target))
        return True

    async def move(self, source: str, target: str) -> bool:
        await self.copy(source, target)
        await self._remove(self.path(source))
        return True

    async def delete(self, *paths: str | list[str]) -> bool:
        ok = True
        for item in paths:
            for p in ([item] if isinstance(item, str) else item):
                if await self._stat(self.path(p)) is None:
                    ok = False
                else:
                    await self._remove(self.path(p))
        return ok

    # -- directories ---------------------------------------------------------------------------------------------------------------
    async def make_directory(self, path: str) -> bool:
        await self._write(self.path(path) + "/", b"", None)
        return True

    async def delete_directory(self, path: str) -> bool:
        base = self.path(path)
        if not base:
            raise PathTraversalError("Refusing to delete the disk root.")
        files, dirs = await self._list(base, True)
        for key in files:
            await self._remove(key)
        for key in dirs:
            await self._remove(key + "/")
        await self._remove(base + "/")
        return True

    async def files(self, directory: str = "") -> list[str]:
        return sorted(self._rel(k) for k in (await self._list(self.path(directory), False))[0])

    async def all_files(self, directory: str = "") -> list[str]:
        return sorted(self._rel(k) for k in (await self._list(self.path(directory), True))[0])

    async def directories(self, directory: str = "") -> list[str]:
        return sorted(self._rel(k) for k in (await self._list(self.path(directory), False))[1])

    async def all_directories(self, directory: str = "") -> list[str]:
        return sorted(self._rel(k) for k in (await self._list(self.path(directory), True))[1])

    # -- URLs & responses ----------------------------------------------------------------------------------------------------------
    def url(self, path: str) -> str:
        key = self.path(path)
        if self.base_url:
            return f"{self.base_url.rstrip('/')}/{self._rel(key)}"
        return self._url(key)

    def _url(self, key: str) -> str:
        raise RuntimeError(f"The [{self.name}] disk has no public URL: set 'url' in config/filesystems.py, or use temporary_url().")

    def temporary_url(self, path: str, expiration: Any) -> str:
        return self._temporary_url(self.path(path), expiration)

    def _temporary_url(self, key: str, expiration: Any) -> str:
        self.path(key)
        return self.app.make("url").temporary_signed_route("storage.serve", expiration, {"disk": self.name, "path": self._rel(key)})

    async def response(self, path: str, headers: dict[str, str] | None = None) -> Response:
        data = await self.get(path)
        return Response(data, headers={"Content-Type": await self.mime_type(path), **(headers or {})})

    async def download(self, path: str, name: str | None = None, headers: dict[str, str] | None = None) -> Response:
        filename = (name or os.path.basename(path)).replace('"', "")
        return await self.response(path, {"Content-Disposition": f'attachment; filename="{filename}"', **(headers or {})})
