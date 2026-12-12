"""Minimal JSON Web Tokens (RFC 7519): RS256 and HS256 only, with the checks that matter (algorithm pinned, signature, exp/nbf)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


class InvalidToken(Exception):
    pass


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception as exc:
        raise InvalidToken("Malformed token.") from exc


def generate_rsa_keys(bits: int = 4096) -> tuple[bytes, bytes]:
    """``(private PEM, public PEM)``."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return private, public


def encode(claims: dict[str, Any], key: bytes | str, algorithm: str = "RS256") -> str:
    header = b64e(json.dumps({"typ": "JWT", "alg": algorithm}, separators=(",", ":")).encode())
    body = b64e(json.dumps(claims, separators=(",", ":"), default=str).encode())
    signing_input = f"{header}.{body}".encode()
    if algorithm == "RS256":
        private = serialization.load_pem_private_key(key if isinstance(key, bytes) else key.encode(), password=None)
        signature = private.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr]
    elif algorithm == "HS256":
        signature = hmac.new(key if isinstance(key, bytes) else key.encode(), signing_input, hashlib.sha256).digest()
    else:
        raise ValueError(f"Unsupported algorithm [{algorithm}].")
    return f"{header}.{body}.{b64e(signature)}"


def decode(token: str, key: bytes | str, algorithm: str = "RS256", leeway: int = 0) -> dict[str, Any]:
    """Verify and return the claims. The algorithm is fixed by the caller, never read from the token (so ``alg: none`` and key-confusion attacks fail)."""
    parts = token.split(".")
    if len(parts) != 3:
        raise InvalidToken("Malformed token.")
    try:
        header = json.loads(b64d(parts[0]))
        claims = json.loads(b64d(parts[1]))
    except ValueError as exc:
        raise InvalidToken("Malformed token.") from exc
    if not isinstance(header, dict) or header.get("alg") != algorithm or not isinstance(claims, dict):
        raise InvalidToken("Unexpected algorithm.")
    signing_input = f"{parts[0]}.{parts[1]}".encode()
    signature = b64d(parts[2])
    if algorithm == "RS256":
        public = serialization.load_pem_public_key(key if isinstance(key, bytes) else key.encode())
        try:
            public.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[call-arg,union-attr]
        except Exception as exc:
            raise InvalidToken("Invalid signature.") from exc
    elif algorithm == "HS256":
        if not hmac.compare_digest(signature, hmac.new(key if isinstance(key, bytes) else key.encode(), signing_input, hashlib.sha256).digest()):
            raise InvalidToken("Invalid signature.")
    else:
        raise ValueError(f"Unsupported algorithm [{algorithm}].")
    now = time.time()
    if "exp" in claims and float(claims["exp"]) + leeway <= now:
        raise InvalidToken("Token has expired.")
    if "nbf" in claims and float(claims["nbf"]) - leeway > now:
        raise InvalidToken("Token is not valid yet.")
    return claims
