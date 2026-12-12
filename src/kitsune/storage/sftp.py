"""SFTP disks (``pip install kitsune-framework[sftp]``). The server's host key must be verified: give ``known_hosts`` or ``host_fingerprint``."""

from __future__ import annotations

import posixpath
import stat
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from kitsune.storage.remote import RemoteDisk


class HostKeyError(ConnectionError):
    """The server presented a host key we were not told to trust."""


class SftpDisk(RemoteDisk):
    def __init__(self, name: str, config: dict[str, Any], app: Any = None) -> None:
        root = config.get("root", "")
        super().__init__(name, app, root, config.get("url"), config.get("visibility", "private"))
        self.absolute = str(root).startswith("/") or not root
        self.config = config
        if not config.get("host"):
            raise ValueError(f"The [{name}] SFTP disk needs a 'host'.")
        if not (config.get("known_hosts") or config.get("host_fingerprint") or config.get("insecure_skip_host_check")):
            raise ValueError(f"The [{name}] SFTP disk must verify the server: set 'known_hosts' (a file) or 'host_fingerprint' (SHA256:...). "
                             "Skipping verification needs 'insecure_skip_host_check': True and exposes the credentials to impersonation.")

    # -- connection ----------------------------------------------------------------------------------------------------------------
    @asynccontextmanager
    async def _sftp(self) -> AsyncIterator[Any]:
        import asyncssh

        cfg = self.config
        fingerprint = cfg.get("host_fingerprint")

        class Client(asyncssh.SSHClient):
            def validate_host_public_key(self, host: str, addr: str, port: int, key: Any) -> bool:
                return key.get_fingerprint("sha256") == fingerprint

        options: dict[str, Any] = {"username": cfg.get("username"), "password": cfg.get("password"), "port": int(cfg.get("port", 22)),
                                   "passphrase": cfg.get("passphrase")}
        if cfg.get("private_key"):
            options["client_keys"] = [cfg["private_key"]] if not str(cfg["private_key"]).lstrip().startswith("-----") else [asyncssh.import_private_key(cfg["private_key"], cfg.get("passphrase"))]
        if fingerprint:
            options["known_hosts"] = ()
        elif cfg.get("known_hosts"):
            options["known_hosts"] = cfg["known_hosts"]
        else:
            options["known_hosts"] = None
        try:
            connection = await asyncssh.connect(cfg["host"], client_factory=Client if fingerprint else asyncssh.SSHClient, connect_timeout=cfg.get("timeout", 10),
                                                **{k: v for k, v in options.items() if v is not None or k == "known_hosts"})
        except asyncssh.HostKeyNotVerifiable as exc:
            raise HostKeyError(str(exc)) from exc
        async with connection:
            async with connection.start_sftp_client() as client:
                yield client

    def _abs(self, key: str) -> str:
        return "/" + key if self.absolute else key

    # -- primitives ----------------------------------------------------------------------------------------------------------------
    async def _read(self, key: str) -> bytes:
        import asyncssh

        async with self._sftp() as sftp:
            try:
                async with sftp.open(self._abs(key), "rb") as handle:
                    return await handle.read()
            except asyncssh.SFTPNoSuchFile as exc:
                raise FileNotFoundError(f"Unable to find a file at path [{self._rel(key)}].") from exc

    async def _write(self, key: str, data: bytes, content_type: str | None) -> None:
        async with self._sftp() as sftp:
            target = self._abs(key.rstrip("/"))
            if key.endswith("/"):
                await sftp.makedirs(target, exist_ok=True)
                return
            await sftp.makedirs(posixpath.dirname(target) or ".", exist_ok=True)
            async with sftp.open(target, "wb") as handle:
                await handle.write(data)
            await sftp.chmod(target, 0o644 if self.visibility == "public" else 0o600)

    async def _stat(self, key: str) -> dict[str, Any] | None:
        import asyncssh

        async with self._sftp() as sftp:
            try:
                attrs = await sftp.stat(self._abs(key.rstrip("/")))
            except asyncssh.SFTPNoSuchFile:
                return None
        if key.endswith("/") and not stat.S_ISDIR(attrs.permissions or 0):
            return None
        return {"size": attrs.size or 0, "mtime": float(attrs.mtime or 0), "mime": None}

    async def _remove(self, key: str) -> None:
        import asyncssh

        async with self._sftp() as sftp:
            target = self._abs(key.rstrip("/"))
            try:
                await (sftp.rmdir(target) if key.endswith("/") else sftp.remove(target))
            except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPFailure):
                pass

    async def _copy_object(self, source: str, target: str) -> None:
        await self._write(target, await self._read(source), None)

    async def _list(self, prefix: str, recursive: bool) -> tuple[list[str], list[str]]:
        import asyncssh

        files: list[str] = []
        directories: list[str] = []

        async def walk(sftp: Any, directory: str) -> None:
            try:
                entries = await sftp.readdir(self._abs(directory))
            except asyncssh.SFTPNoSuchFile:
                return
            for entry in entries:
                if entry.filename in (".", ".."):
                    continue
                key = f"{directory}/{entry.filename}".lstrip("/")
                if stat.S_ISDIR(entry.attrs.permissions or 0):
                    directories.append(key)
                    if recursive:
                        await walk(sftp, key)
                else:
                    files.append(key)

        async with self._sftp() as sftp:
            await walk(sftp, prefix.rstrip("/"))
        return files, directories
