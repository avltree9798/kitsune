"""Temporary uploads: the browser sends a file once, gets back a signed reference, and puts that reference in a component property."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from pathlib import Path
from typing import Any

PREFIX = "livewire-file:"
SAFE = re.compile(r"[^A-Za-z0-9._-]+")


class TemporaryUploadedFile:
    def __init__(self, directory: Path, stored: str, original: str) -> None:
        self.directory, self.stored, self.original = directory, stored, original

    @property
    def path(self) -> Path:
        return self.directory / self.stored

    def get_client_original_name(self) -> str:
        return self.original

    def get_size(self) -> int:
        return self.path.stat().st_size

    def extension(self) -> str:
        return Path(self.original).suffix.lstrip(".").lower()

    def get_content(self) -> bytes:
        return self.path.read_bytes()

    async def store(self, directory: str, disk: Any, name: str | None = None) -> str:
        """Move the upload to ``directory`` on a storage disk (``app.make("storage").disk()``) and return its path."""
        target = f"{directory.strip('/')}/{name or secrets.token_hex(8) + '.' + self.extension()}"
        await disk.put(target, self.get_content())
        return target

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)

    def to_state(self) -> dict[str, str]:
        return {"stored": self.stored, "original": self.original}

    base_directory: Path = Path("storage/app/livewire-tmp")

    @classmethod
    def from_state(cls, state: dict[str, str]) -> "TemporaryUploadedFile":
        stored = state["stored"]
        if "/" in stored or "\\" in stored or stored.startswith("."):
            raise ValueError("Invalid upload reference.")
        return cls(cls.base_directory, stored, state["original"])


class Uploads:
    def __init__(self, app: Any) -> None:
        self.app = app

    @property
    def directory(self) -> Path:
        path = Path(self.app.base_path("storage", "app", "livewire-tmp"))
        path.mkdir(parents=True, exist_ok=True)
        TemporaryUploadedFile.base_directory = path
        return path

    def _signature(self, stored: str) -> str:
        key = str(self.app.make("config").get("app.key", ""))
        return hmac.new(key.encode(), stored.encode(), hashlib.sha256).hexdigest()[:24]

    def save(self, original: str, content: bytes) -> str:
        suffix = SAFE.sub("_", Path(original).suffix.lower())[:12]
        stored = f"{secrets.token_hex(12)}{suffix}"
        (self.directory / stored).write_bytes(content)
        (self.directory / f"{stored}.name").write_text(original)
        return f"{PREFIX}{stored}.{self._signature(stored)}"

    def revive(self, reference: str) -> TemporaryUploadedFile | None:
        if not reference.startswith(PREFIX):
            return None
        stored, _, signature = reference[len(PREFIX):].rpartition(".")
        if not stored or not hmac.compare_digest(signature, self._signature(stored)) or "/" in stored or not (self.directory / stored).is_file():
            return None
        original = (self.directory / f"{stored}.name").read_text() if (self.directory / f"{stored}.name").is_file() else stored
        return TemporaryUploadedFile(self.directory, stored, original)
