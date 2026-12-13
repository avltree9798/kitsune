"""The Pusher Channels protocol (version 7): message framing, error codes and the two kinds of signature (WebSocket subscriptions and the HTTP API)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import parse_qsl

PROTOCOL_VERSION = 7
MAX_EVENT_BYTES = 10_240            # the HTTP API refuses an event whose data is larger than this
MAX_CHANNELS_PER_EVENT = 100
MAX_BATCH = 10
TIMESTAMP_TOLERANCE = 600           # seconds an API request signature stays valid

ERRORS = {
    4001: "Application does not exist",
    4003: "Application is disabled",
    4004: "Application is over connection quota",
    4009: "Connection is unauthorized",
    4100: "Over capacity",
    4200: "Generic reconnect immediately",
    4201: "Pong reply not received in time",
    4202: "Closed after inactivity",
    4301: "Client event rate limit exceeded",
}


class ApiAuthError(Exception):
    """An HTTP API request whose signature, timestamp or body hash is wrong (answered with 401)."""


def encode(event: str, data: Any = None, channel: str | None = None) -> str:
    """A frame as the Pusher protocol writes it: ``data`` is itself a JSON *string*."""
    frame: dict[str, Any] = {"event": event}
    if channel is not None:
        frame["channel"] = channel
    if data is not None:
        frame["data"] = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))
    return json.dumps(frame, separators=(",", ":"))


def error_frame(code: int, message: str | None = None) -> str:
    return encode("pusher:error", {"code": code, "message": message or ERRORS.get(code, "Error")})


def hmac_sha256(secret: str, text: str) -> str:
    return hmac.new(secret.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def channel_auth(key: str, secret: str, socket_id: str, channel: str, channel_data: str | None = None) -> str:
    """What the application's auth endpoint returns for a private or presence channel: ``key:signature``."""
    to_sign = f"{socket_id}:{channel}" + (f":{channel_data}" if channel_data is not None else "")
    return f"{key}:{hmac_sha256(secret, to_sign)}"


def verify_channel_auth(key: str, secret: str, auth: Any, socket_id: str, channel: str, channel_data: str | None = None) -> bool:
    return isinstance(auth, str) and hmac.compare_digest(auth, channel_auth(key, secret, socket_id, channel, channel_data))


def user_auth(key: str, secret: str, socket_id: str, user_data: str) -> str:
    return f"{key}:{hmac_sha256(secret, f'{socket_id}::user::{user_data}')}"


def is_presence(channel: str) -> bool:
    return channel.startswith(("presence-", "presence-cache-"))


def is_private(channel: str) -> bool:
    return channel.startswith(("private-", "presence-", "private-cache-", "private-encrypted-"))


def is_cache(channel: str) -> bool:
    return channel.startswith(("cache-", "private-cache-", "presence-cache-"))


def valid_channel_name(name: Any) -> bool:
    return isinstance(name, str) and 0 < len(name) <= 200 and all(c.isalnum() or c in "_-=@,.;:" for c in name)


# -- the HTTP API ---------------------------------------------------------------------------------------------------------------------------
def string_to_sign(method: str, path: str, params: dict[str, str]) -> str:
    query = "&".join(f"{k.lower()}={v}" for k, v in sorted(params.items(), key=lambda kv: kv[0].lower()) if k != "auth_signature")
    return f"{method.upper()}\n{path}\n{query}"


def sign_request(key: str, secret: str, method: str, path: str, params: dict[str, Any] | None = None, body: bytes = b"", timestamp: int | None = None) -> dict[str, str]:
    """The query parameters for an authenticated API call (what the official Pusher server libraries send)."""
    query = {k: str(v) for k, v in (params or {}).items()}
    query.update({"auth_key": key, "auth_timestamp": str(int(timestamp if timestamp is not None else time.time())), "auth_version": "1.0"})
    if body:
        query["body_md5"] = hashlib.md5(body, usedforsecurity=False).hexdigest()
    query["auth_signature"] = hmac_sha256(secret, string_to_sign(method, path, query))
    return query


def verify_request(key: str, secret: str, method: str, path: str, query_string: str, body: bytes, now: float | None = None) -> None:
    params = dict(parse_qsl(query_string, keep_blank_values=True))
    if params.get("auth_key") != key:
        raise ApiAuthError("Unknown auth_key")
    try:
        stamp = int(params.get("auth_timestamp", ""))
    except ValueError:
        raise ApiAuthError("Missing or invalid auth_timestamp") from None
    if abs((now if now is not None else time.time()) - stamp) > TIMESTAMP_TOLERANCE:
        raise ApiAuthError("The auth_timestamp is outside the allowed window")
    if body and params.get("body_md5") != hashlib.md5(body, usedforsecurity=False).hexdigest():
        raise ApiAuthError("The body_md5 does not match the body")
    if not hmac.compare_digest(params.get("auth_signature", ""), hmac_sha256(secret, string_to_sign(method, path, params))):
        raise ApiAuthError("Authentication signature invalid")
