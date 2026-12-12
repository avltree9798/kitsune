"""Password hashing (Laravel's ``Hash``): scrypt by default, PBKDF2 as a fallback. Constant-time verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import os
from typing import Any


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.b64decode(s + "=" * (-len(s) % 4))


class HashManager:
    PBKDF2_ITERATIONS = 600_000

    def __init__(self, app: Any = None) -> None:
        self.app = app

    @property
    def config(self) -> dict[str, Any]:
        return self.app.make("config").get("hashing", {}) if self.app is not None else {}

    def make(self, value: str, **options: Any) -> str:
        driver = options.pop("driver", None) or self.config.get("driver", "scrypt")
        if driver == "scrypt":
            cfg = {**self.config.get("scrypt", {"n": 16384, "r": 8, "p": 1}), **options}
            return self._scrypt(value, int(cfg["n"]), int(cfg["r"]), int(cfg["p"]))
        if driver == "pbkdf2":
            return self._pbkdf2(value, int(options.get("rounds", self.PBKDF2_ITERATIONS)))
        raise ValueError(f"Unsupported hash driver [{driver}].")

    def _scrypt(self, value: str, n: int, r: int, p: int) -> str:
        salt = os.urandom(16)
        digest = hashlib.scrypt(value.encode(), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=256 * n * r + 2**22)
        return f"$scrypt$ln={int(math.log2(n))},r={r},p={p}${_b64e(salt)}${_b64e(digest)}"

    def _pbkdf2(self, value: str, rounds: int) -> str:
        salt = os.urandom(16)
        digest = hashlib.pbkdf2_hmac("sha256", value.encode(), salt, rounds, 32)
        return f"$pbkdf2-sha256$i={rounds}${_b64e(salt)}${_b64e(digest)}"

    def info(self, hashed: str) -> dict[str, Any]:
        try:
            _, algo, params, _salt, _digest = hashed.split("$")
            return {"algo": algo, "options": dict(kv.split("=") for kv in params.split(","))}
        except ValueError:
            return {"algo": None, "options": {}}

    def check(self, value: str, hashed: str | None) -> bool:
        if not hashed or not value and value != "":
            return False
        try:
            _, algo, params, salt_s, digest_s = hashed.split("$")
            opts = dict(kv.split("=") for kv in params.split(","))
            salt, expected = _b64d(salt_s), _b64d(digest_s)
            if algo == "scrypt":
                n, r, p = 2 ** int(opts["ln"]), int(opts["r"]), int(opts["p"])
                actual = hashlib.scrypt(value.encode(), salt=salt, n=n, r=r, p=p, dklen=len(expected), maxmem=256 * n * r + 2**22)
            elif algo == "pbkdf2-sha256":
                actual = hashlib.pbkdf2_hmac("sha256", value.encode(), salt, int(opts["i"]), len(expected))
            else:
                return False
            return hmac.compare_digest(actual, expected)
        except (ValueError, KeyError):
            return False

    def needs_rehash(self, hashed: str, **options: Any) -> bool:
        info = self.info(hashed)
        driver = self.config.get("driver", "scrypt")
        if info["algo"] != driver.replace("pbkdf2", "pbkdf2-sha256"):
            return True
        if driver == "scrypt":
            cfg = {**self.config.get("scrypt", {"n": 16384, "r": 8, "p": 1}), **options}
            o = info["options"]
            return (int(o.get("ln", 0)), int(o.get("r", 0)), int(o.get("p", 0))) != (int(math.log2(int(cfg["n"]))), int(cfg["r"]), int(cfg["p"]))
        return False
