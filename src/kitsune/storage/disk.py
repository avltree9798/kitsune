"""Filesystem disks (Laravel's ``Storage``): a local-disk driver with traversal-proof paths."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import os
import secrets
import shutil
from pathlib import Path
from typing import Any, BinaryIO

from kitsune.http.response import FileResponse, Response


class PathTraversalError(ValueError):
    """A path tried to escape the disk's root."""


class LocalDisk:
    def __init__(self, root: str, url: str | None = None, name: str = "local", app: Any = None, visibility: str = "private") -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.base_url = url
        self.name = name
        self.app = app
        self.visibility = visibility

    # -- path safety -------------------------------------------------------------------------------------------
    def path(self, relative: str) -> str:
        """Absolute path for ``relative``; raises :class:`PathTraversalError` if it would leave the root."""
        if "\x00" in relative:
            raise PathTraversalError("Null byte in path.")
        candidate = (self.root / relative.replace("\\", "/").lstrip("/")).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise PathTraversalError(f"Path [{relative}] escapes the disk root.")
        return str(candidate)

    def _rel(self, absolute: Path) -> str:
        return absolute.relative_to(self.root).as_posix()

    # -- reading ---------------------------------------------------------------------------------------------------
    async def exists(self, path: str) -> bool:
        return await asyncio.to_thread(os.path.exists, self.path(path))

    async def missing(self, path: str) -> bool:
        return not await self.exists(path)

    async def get(self, path: str) -> bytes:
        return await asyncio.to_thread(Path(self.path(path)).read_bytes)

    async def get_text(self, path: str, encoding: str = "utf-8") -> str:
        return (await self.get(path)).decode(encoding)

    async def size(self, path: str) -> int:
        return (await asyncio.to_thread(os.stat, self.path(path))).st_size

    async def last_modified(self, path: str) -> float:
        return (await asyncio.to_thread(os.stat, self.path(path))).st_mtime

    async def mime_type(self, path: str) -> str:
        from kitsune.validation.sniff import sniff_mime

        data = (await asyncio.to_thread(Path(self.path(path)).read_bytes))[:4096]
        sniffed = sniff_mime(data)
        return sniffed if sniffed not in ("text/plain", "application/octet-stream") else (mimetypes.guess_type(path)[0] or sniffed)

    # -- writing -----------------------------------------------------------------------------------------------------
    async def put(self, path: str, contents: bytes | str | BinaryIO | Any) -> str:
        """Write ``contents`` (bytes, text, a binary file object or an uploaded file) to ``path``."""
        target = Path(self.path(path))
        data = await _bytes(contents)
        await asyncio.to_thread(_write, target, data)
        return path

    async def put_file(self, directory: str, upload: Any, name: str | None = None) -> str:
        """Store an uploaded file under a hashed name (the client's filename is never trusted); returns the path."""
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
        dest = Path(self.path(target))
        await asyncio.to_thread(lambda: (dest.parent.mkdir(parents=True, exist_ok=True), shutil.copy2(self.path(source), dest)))
        return True

    async def move(self, source: str, target: str) -> bool:
        dest = Path(self.path(target))
        await asyncio.to_thread(lambda: (dest.parent.mkdir(parents=True, exist_ok=True), shutil.move(self.path(source), dest)))
        return True

    async def delete(self, *paths: str | list[str]) -> bool:
        flat = [p for item in paths for p in ([item] if isinstance(item, str) else item)]
        ok = True
        for p in flat:
            try:
                await asyncio.to_thread(os.remove, self.path(p))
            except FileNotFoundError:
                ok = False
        return ok

    # -- directories -------------------------------------------------------------------------------------------------------
    async def make_directory(self, path: str) -> bool:
        await asyncio.to_thread(Path(self.path(path)).mkdir, parents=True, exist_ok=True)
        return True

    async def delete_directory(self, path: str) -> bool:
        target = Path(self.path(path))
        if target == self.root:
            raise PathTraversalError("Refusing to delete the disk root.")
        await asyncio.to_thread(shutil.rmtree, target, True)
        return True

    async def files(self, directory: str = "") -> list[str]:
        base = Path(self.path(directory))
        return sorted(self._rel(p) for p in await asyncio.to_thread(lambda: [p for p in base.iterdir() if p.is_file()])) if base.is_dir() else []

    async def all_files(self, directory: str = "") -> list[str]:
        base = Path(self.path(directory))
        return sorted(self._rel(p) for p in await asyncio.to_thread(lambda: [p for p in base.rglob("*") if p.is_file()])) if base.is_dir() else []

    async def directories(self, directory: str = "") -> list[str]:
        base = Path(self.path(directory))
        return sorted(self._rel(p) for p in await asyncio.to_thread(lambda: [p for p in base.iterdir() if p.is_dir()])) if base.is_dir() else []

    async def all_directories(self, directory: str = "") -> list[str]:
        base = Path(self.path(directory))
        return sorted(self._rel(p) for p in await asyncio.to_thread(lambda: [p for p in base.rglob("*") if p.is_dir()])) if base.is_dir() else []

    # -- URLs & responses -------------------------------------------------------------------------------------------------------
    def url(self, path: str) -> str:
        if self.base_url is None:
            raise RuntimeError(f"The [{self.name}] disk has no public URL: set 'url' in config/filesystems.py, or use temporary_url().")
        self.path(path)                                      # validates the path
        return f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"

    def temporary_url(self, path: str, expiration: Any) -> str:
        """A signed, expiring URL served by the framework (needs ``serve: True`` on the disk)."""
        self.path(path)
        return self.app.make("url").temporary_signed_route("storage.serve", expiration, {"disk": self.name, "path": path})

    def download(self, path: str, name: str | None = None, headers: dict[str, str] | None = None) -> Response:
        return FileResponse(self.path(path), filename=name or os.path.basename(path), headers=headers)

    def response(self, path: str, headers: dict[str, str] | None = None) -> Response:
        return FileResponse(self.path(path), headers=headers)


def _write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)                                 # never leaves a half-written file behind


async def _bytes(contents: Any) -> bytes:
    if isinstance(contents, bytes):
        return contents
    if isinstance(contents, str):
        return contents.encode()
    if hasattr(contents, "read"):
        if hasattr(contents, "seek"):
            r = contents.seek(0)
            if asyncio.iscoroutine(r):
                await r
        out = contents.read()
        out = await out if asyncio.iscoroutine(out) else out
        return out if isinstance(out, bytes) else str(out).encode()
    raise TypeError(f"Cannot store {type(contents).__name__}")


class FakeDisk(LocalDisk):
    """``Storage.fake()``: a temporary disk with assertions."""

    def __init__(self, name: str, app: Any, url: str | None = None) -> None:
        import tempfile

        self._tmp = tempfile.mkdtemp(prefix=f"kitsune-fake-{name}-")
        super().__init__(self._tmp, url, name, app)

    def assert_exists(self, path: str) -> None:
        assert os.path.exists(self.path(path)), f"Unable to find a file at path [{path}]."

    def assert_missing(self, path: str) -> None:
        assert not os.path.exists(self.path(path)), f"Found unexpected file at path [{path}]."

    def cleanup(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


class FilesystemManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._disks: dict[str, LocalDisk] = {}

    def disk(self, name: str | None = None) -> LocalDisk:
        cfg = self.app.make("config").get("filesystems", {})
        name = name or cfg.get("default", "local")
        if name not in self._disks:
            dcfg = cfg.get("disks", {}).get(name)
            if dcfg is None:
                raise KeyError(f"Disk [{name}] is not configured.")
            self._disks[name] = self._build(name, dcfg)
        return self._disks[name]

    def _build(self, name: str, dcfg: dict[str, Any]) -> Any:
        driver = dcfg.get("driver", "local")
        if driver == "local":
            return LocalDisk(self.app.resolve_path(dcfg.get("root", "storage/app")), dcfg.get("url"), name, self.app, dcfg.get("visibility", "private"))
        if driver == "s3":
            from kitsune.storage.s3 import S3Disk

            return S3Disk(name, dcfg, self.app)
        if driver == "sftp":
            from kitsune.storage.sftp import SftpDisk

            return SftpDisk(name, dcfg, self.app)
        raise ValueError(f"Unsupported disk driver [{driver}].")

    def fake(self, name: str | None = None) -> FakeDisk:
        cfg = self.app.make("config").get("filesystems", {})
        name = name or cfg.get("default", "local")
        fake = FakeDisk(name, self.app, cfg.get("disks", {}).get(name, {}).get("url"))
        self._disks[name] = fake
        return fake

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)
        return getattr(self.disk(), item)
