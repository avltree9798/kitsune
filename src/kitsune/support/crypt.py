"""Application encryption (Laravel's ``Crypt``): Fernet (AES-128-CBC + HMAC-SHA256) with purpose-derived subkeys."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class DecryptException(Exception):
    """The payload is malformed, tampered with, or was encrypted with a different key."""


class MissingKeyException(RuntimeError):
    pass


def parse_key(raw: str | None) -> bytes:
    """Decode ``APP_KEY`` (``base64:...`` or a raw string) into key bytes."""
    if not raw:
        raise MissingKeyException("No application encryption key has been specified. Run `python shokunin key:generate`.")
    raw = str(raw)
    if raw.startswith("base64:"):
        try:
            return base64.b64decode(raw[7:], validate=True)
        except ValueError as exc:
            raise MissingKeyException("APP_KEY is not valid base64.") from exc
    return raw.encode()


def derive(key: bytes, purpose: str) -> bytes:
    """A 32-byte subkey for one purpose, so that encryption, signing and sessions never share a raw key."""
    return hmac.new(key, f"kitsune:{purpose}".encode(), hashlib.sha256).digest()


class Crypt:
    def __init__(self, app: Any) -> None:
        self.app = app

    def _keys(self) -> list[bytes]:
        cfg = self.app.make("config")
        raw = [cfg.get("app.key"), *(cfg.get("app.previous_keys", []) or [])]
        return [parse_key(r) for r in raw if r]

    def _fernet(self) -> MultiFernet:
        keys = self._keys()
        if not keys:
            raise MissingKeyException("No application encryption key has been specified. Run `python shokunin key:generate`.")
        return MultiFernet([Fernet(base64.urlsafe_b64encode(derive(k, "encryption"))) for k in keys])

    def encrypt_string(self, value: str) -> str:
        return self._fernet().encrypt(value.encode()).decode()

    def decrypt_string(self, payload: str) -> str:
        try:
            return self._fernet().decrypt(payload.encode()).decode()
        except (InvalidToken, ValueError, UnicodeError) as exc:
            raise DecryptException("The payload is invalid.") from exc

    def encrypt(self, value: Any) -> str:
        """Encrypt any JSON-serialisable value."""
        return self.encrypt_string(json.dumps(value, default=str))

    def decrypt(self, payload: str) -> Any:
        try:
            return json.loads(self.decrypt_string(payload))
        except ValueError as exc:
            raise DecryptException("The payload is invalid.") from exc

    def rotate(self, payload: str) -> str:
        """Re-encrypt ``payload`` under the current key (after ``app.previous_keys`` rotation)."""
        return self._fernet().rotate(payload.encode()).decode()
