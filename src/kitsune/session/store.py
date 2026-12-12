"""Session store, drivers and manager."""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from kitsune.support.helpers import data_forget, data_get, data_has, data_set

_ID = re.compile(r"^[A-Za-z0-9]{40}$")
_ARRAY_STORAGE: dict[str, tuple[float, str]] = {}


def new_id() -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(40))


class ArrayHandler:
    """In-memory sessions (process-global — good for tests and single-process dev)."""

    def __init__(self, lifetime_minutes: int) -> None:
        self.lifetime = lifetime_minutes * 60

    def read(self, sid: str) -> str:
        entry = _ARRAY_STORAGE.get(sid)
        if not entry or time.time() - entry[0] > self.lifetime:
            _ARRAY_STORAGE.pop(sid, None)
            return ""
        return entry[1]

    def write(self, sid: str, data: str) -> None:
        _ARRAY_STORAGE[sid] = (time.time(), data)

    def destroy(self, sid: str) -> None:
        _ARRAY_STORAGE.pop(sid, None)


class FileHandler:
    def __init__(self, path: str, lifetime_minutes: int) -> None:
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.lifetime = lifetime_minutes * 60

    def _file(self, sid: str) -> Path:
        if not _ID.match(sid):  # ids come from cookies: never let them influence the path
            raise ValueError("Invalid session id")
        return self.path / sid

    def read(self, sid: str) -> str:
        f = self._file(sid)
        if f.is_file() and time.time() - f.stat().st_mtime <= self.lifetime:
            return f.read_text(encoding="utf-8")
        return ""

    def write(self, sid: str, data: str) -> None:
        f = self._file(sid)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, f)

    def destroy(self, sid: str) -> None:
        try:
            self._file(sid).unlink()
        except (FileNotFoundError, ValueError):
            pass


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


class DatabaseHandler:
    """Sessions in a table (``shokunin session:table``): ``id``, ``payload``, ``last_activity``."""

    def __init__(self, db: Any, table: str, lifetime_minutes: int, connection: str | None = None) -> None:
        self.db, self.table, self.connection = db, table, connection
        self.lifetime = lifetime_minutes * 60

    def _q(self) -> Any:
        return self.db.table(self.table, self.connection)

    async def read(self, sid: str) -> str:
        row = await self._q().where("id", sid).first()
        if row is None or row["last_activity"] < time.time() - self.lifetime:
            return ""
        return row["payload"]

    async def write(self, sid: str, data: str) -> None:
        await self._q().where("id", sid).delete()
        await self._q().insert({"id": sid, "payload": data, "last_activity": int(time.time())})

    async def destroy(self, sid: str) -> None:
        await self._q().where("id", sid).delete()


class CacheHandler:
    """Sessions in a cache store, which makes Redis (or memcached-style) sessions a one-line configuration."""

    def __init__(self, repository: Any, lifetime_minutes: int) -> None:
        self.repo, self.lifetime = repository, lifetime_minutes * 60

    async def read(self, sid: str) -> str:
        return await self.repo.get(f"session:{sid}", "")

    async def write(self, sid: str, data: str) -> None:
        await self.repo.put(f"session:{sid}", data, self.lifetime)

    async def destroy(self, sid: str) -> None:
        await self.repo.forget(f"session:{sid}")


class CookieHandler:
    """Keeps the whole session in the (encrypted) cookie: no server storage, ~4 KB limit.

    ``payload`` is the cookie value as it travels, base64url-encoded so it is always cookie-safe (JSON contains quotes and commas,
    which cookie escaping would otherwise mangle).
    """

    def __init__(self) -> None:
        self.payload = ""

    def read(self, sid: str) -> str:
        try:
            return base64.urlsafe_b64decode(self.payload.encode()).decode() if self.payload else ""
        except (ValueError, UnicodeError):
            return ""                                   # a malformed cookie is an empty session

    def write(self, sid: str, data: str) -> None:
        self.payload = base64.urlsafe_b64encode(data.encode()).decode()

    def destroy(self, sid: str) -> None:
        self.payload = ""


class Store:
    def __init__(self, name: str, handler: Any, session_id: str | None = None) -> None:
        self.name = name
        self.handler = handler
        self.id = session_id if session_id and _ID.match(session_id) else new_id()
        self.attributes: dict[str, Any] = {}
        self.started = False
        self._destroy: list[str] = []          # old ids removed at save time, keeping regenerate()/invalidate() synchronous

    # -- lifecycle ---------------------------------------------------------------------
    async def start(self) -> bool:
        raw = await _maybe(self.handler.read(self.id))
        if raw:
            try:
                self.attributes = json.loads(raw)
            except ValueError:
                self.attributes = {}
        if "_token" not in self.attributes:
            self.regenerate_token()
        self.started = True
        return True

    async def save(self) -> None:
        self.age_flash_data()
        for old in self._destroy:
            await _maybe(self.handler.destroy(old))
        self._destroy = []
        await _maybe(self.handler.write(self.id, json.dumps(self.attributes, default=str)))
        self.started = False

    def regenerate(self, destroy: bool = False) -> bool:
        if destroy:
            self._destroy.append(self.id)
        self.id = new_id()
        return True

    def invalidate(self) -> bool:
        self.flush()
        return self.regenerate(destroy=True)

    # -- attributes ---------------------------------------------------------------------------
    def all(self) -> dict[str, Any]:
        return self.attributes

    def get(self, key: str, default: Any = None) -> Any:
        return data_get(self.attributes, key, default)

    def has(self, key: str) -> bool:
        return self.get(key) is not None

    def exists(self, key: str) -> bool:
        return data_has(self.attributes, key)

    def put(self, key: str | dict[str, Any], value: Any = None) -> None:
        for k, v in (key.items() if isinstance(key, dict) else [(key, value)]):
            data_set(self.attributes, k, v)

    def push(self, key: str, value: Any) -> None:
        arr = list(self.get(key, []) or [])
        arr.append(value)
        self.put(key, arr)

    def pull(self, key: str, default: Any = None) -> Any:
        val = self.get(key, default)
        self.forget(key)
        return val

    def forget(self, *keys: str) -> None:
        for k in keys:
            data_forget(self.attributes, k)

    def flush(self) -> None:
        self.attributes = {}

    def increment(self, key: str, amount: int = 1) -> int:
        v = int(self.get(key, 0)) + amount
        self.put(key, v)
        return v

    def decrement(self, key: str, amount: int = 1) -> int:
        return self.increment(key, -amount)

    # -- flash data --------------------------------------------------------------------------------
    def flash(self, key: str, value: Any = True) -> None:
        self.put(key, value)
        self.put("_flash.new", [k for k in self.get("_flash.new", []) if k != key] + [key])
        self.put("_flash.old", [k for k in self.get("_flash.old", []) if k != key])

    def now(self, key: str, value: Any) -> None:
        self.put(key, value)
        self.push("_flash.old", key)

    def reflash(self) -> None:
        self.put("_flash.new", list(self.get("_flash.old", [])) + list(self.get("_flash.new", [])))
        self.put("_flash.old", [])

    def keep(self, *keys: str) -> None:
        keys_l = list(keys)
        self.put("_flash.new", list(self.get("_flash.new", [])) + keys_l)
        self.put("_flash.old", [k for k in self.get("_flash.old", []) if k not in keys_l])

    def age_flash_data(self) -> None:
        for key in self.get("_flash.old", []):
            self.forget(key)
        self.put("_flash.old", list(self.get("_flash.new", [])))
        self.put("_flash.new", [])

    # -- tokens & urls ----------------------------------------------------------------------------------
    def token(self) -> str:
        return self.get("_token")

    def regenerate_token(self) -> None:
        self.put("_token", secrets.token_urlsafe(30))

    def previous_url(self) -> str | None:
        return self.get("_previous.url")

    def set_previous_url(self, url: str) -> None:
        self.put("_previous.url", url)


class SessionManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._array: ArrayHandler | None = None

    @property
    def config(self) -> dict[str, Any]:
        return self.app.make("config").get("session", {})

    def handler(self) -> Any:
        cfg = self.config
        driver = cfg.get("driver", "file")
        lifetime = int(cfg.get("lifetime", 120))
        if driver == "array":
            self._array = self._array or ArrayHandler(lifetime)
            return self._array
        if driver == "file":
            return FileHandler(self.app.resolve_path(cfg.get("files", "storage/framework/sessions")), lifetime)
        if driver == "database":
            return DatabaseHandler(self.app.make("db"), cfg.get("table", "sessions"), lifetime, cfg.get("connection"))
        if driver == "cache":
            return CacheHandler(self.app.make("cache").store(cfg.get("store")), lifetime)
        if driver == "cookie":
            return CookieHandler()
        raise ValueError(f"Unsupported session driver [{driver}].")

    def build(self, session_id: str | None = None) -> Store:
        return Store(self.config.get("cookie", "kitsune_session"), self.handler(), session_id)

    # -- signed cookie ----------------------------------------------------------------------------------------
    def _key(self) -> bytes | None:
        from kitsune.support.crypt import derive, parse_key

        raw = self.app.make("config").get("app.key")
        return derive(parse_key(raw), "session") if raw else None

    def sign(self, session_id: str) -> str:
        key = self._key()
        if key is None:
            return session_id
        sig = base64.urlsafe_b64encode(hmac.new(key, session_id.encode(), hashlib.sha256).digest()).decode().rstrip("=")
        return f"{session_id}.{sig}"

    def unsign(self, cookie_value: str | None) -> str | None:
        if not cookie_value:
            return None
        key = self._key()
        if key is None:
            return cookie_value
        sid, _, sig = cookie_value.partition(".")
        expected = base64.urlsafe_b64encode(hmac.new(key, sid.encode(), hashlib.sha256).digest()).decode().rstrip("=")
        return sid if sig and hmac.compare_digest(sig, expected) else None
