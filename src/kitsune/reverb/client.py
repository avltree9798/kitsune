"""A client for the Pusher HTTP API: how a Kitsune application publishes to Reverb (or to Pusher itself)."""

from __future__ import annotations

import json
from typing import Any

import httpx

from kitsune.reverb.protocol import sign_request


class PusherClient:
    def __init__(self, app_id: str, key: str, secret: str, host: str = "127.0.0.1", port: int = 8080, scheme: str = "http", timeout: float = 10.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.app_id, self.key, self.secret = app_id, key, secret
        self.base = f"{scheme}://{host}:{port}"
        self.timeout, self.transport = timeout, transport

    async def _call(self, method: str, path: str, params: dict[str, Any] | None = None, payload: Any = None) -> Any:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else b""
        query = sign_request(self.key, self.secret, method, path, params, body)
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as http:
            response = await http.request(method, self.base + path, params=query, content=body, headers={"Content-Type": "application/json"} if body else None)
        if response.status_code >= 400:
            raise RuntimeError(f"Pusher API {method} {path} failed with {response.status_code}: {response.text}")
        return response.json()

    async def trigger(self, channels: str | list[str], event: str, data: Any, socket_id: str | None = None) -> Any:
        names = [channels] if isinstance(channels, str) else list(channels)
        payload: dict[str, Any] = {"name": event, "channels": names, "data": data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))}
        if socket_id:
            payload["socket_id"] = socket_id
        return await self._call("POST", f"/apps/{self.app_id}/events", None, payload)

    async def trigger_batch(self, batch: list[dict[str, Any]]) -> Any:
        events = [{**e, "data": e["data"] if isinstance(e["data"], str) else json.dumps(e["data"], separators=(",", ":"))} for e in batch]
        return await self._call("POST", f"/apps/{self.app_id}/batch_events", None, {"batch": events})

    async def channels(self, prefix: str | None = None, info: str | None = None) -> Any:
        params = {k: v for k, v in (("filter_by_prefix", prefix), ("info", info)) if v}
        return (await self._call("GET", f"/apps/{self.app_id}/channels", params))["channels"]

    async def channel(self, name: str, info: str | None = None) -> Any:
        return await self._call("GET", f"/apps/{self.app_id}/channels/{name}", {"info": info} if info else None)

    async def users(self, channel: str) -> list[dict[str, Any]]:
        return (await self._call("GET", f"/apps/{self.app_id}/channels/{channel}/users"))["users"]

    async def terminate_user_connections(self, user_id: str) -> Any:
        return await self._call("POST", f"/apps/{self.app_id}/users/{user_id}/terminate_connections", None, {})
