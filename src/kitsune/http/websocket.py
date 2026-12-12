"""The WebSocket connection object handed to websocket route handlers."""

from __future__ import annotations

import json
from typing import Any, AsyncIterator


class WebSocketDisconnect(Exception):
    def __init__(self, code: int = 1000, reason: str | None = None) -> None:
        super().__init__(f"WebSocket closed with code {code}")
        self.code, self.reason = code, reason


class WebSocket:
    def __init__(self, request: Any, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self.request = request
        self.scope = scope
        self._receive = receive
        self._send = send
        self.state = "connecting"            # connecting -> connected -> closed

    # -- request-like conveniences ----------------------------------------------------------------------------------
    @property
    def headers(self) -> Any:
        return self.request.headers

    @property
    def query_params(self) -> Any:
        return self.request.query_params

    @property
    def cookies(self) -> dict[str, str]:
        return self.request.cookies

    @property
    def url(self) -> Any:
        return self.request.url

    @property
    def client(self) -> Any:
        return self.request.client

    @property
    def params(self) -> dict[str, Any]:
        return self.request.route_params

    async def user(self, guard: str | None = None) -> Any:
        return await self.request.user(guard)

    # -- lifecycle ---------------------------------------------------------------------------------------------------------------
    async def accept(self, subprotocol: str | None = None) -> None:
        if self.state == "connecting":
            message = await self._receive()
            if message["type"] != "websocket.connect":
                raise RuntimeError(f"Expected websocket.connect, got {message['type']}.")
            await self._send({"type": "websocket.accept", "subprotocol": subprotocol, "headers": []})
            self.state = "connected"

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        if self.state != "closed":
            await self._send({"type": "websocket.close", "code": code, "reason": reason or ""})
            self.state = "closed"

    async def _incoming(self) -> dict[str, Any]:
        if self.state != "connected":
            raise RuntimeError("The WebSocket is not connected; call accept() first.")
        message = await self._receive()
        if message["type"] == "websocket.disconnect":
            self.state = "closed"
            raise WebSocketDisconnect(message.get("code", 1005), message.get("reason"))
        return message

    async def receive_text(self) -> str:
        message = await self._incoming()
        return message["text"] if message.get("text") is not None else message["bytes"].decode()

    async def receive_bytes(self) -> bytes:
        message = await self._incoming()
        return message["bytes"] if message.get("bytes") is not None else message["text"].encode()

    async def receive_json(self) -> Any:
        return json.loads(await self.receive_text())

    async def send_text(self, data: str) -> None:
        await self._outgoing({"type": "websocket.send", "text": data})

    async def send_bytes(self, data: bytes) -> None:
        await self._outgoing({"type": "websocket.send", "bytes": data})

    async def send_json(self, data: Any) -> None:
        from kitsune.http.response import dumps

        await self.send_text(dumps(data))

    async def _outgoing(self, message: dict[str, Any]) -> None:
        if self.state != "connected":
            raise RuntimeError("The WebSocket is not connected.")
        await self._send(message)

    async def iter_text(self) -> AsyncIterator[str]:
        try:
            while True:
                yield await self.receive_text()
        except WebSocketDisconnect:
            return

    async def iter_json(self) -> AsyncIterator[Any]:
        try:
            while True:
                yield await self.receive_json()
        except WebSocketDisconnect:
            return
