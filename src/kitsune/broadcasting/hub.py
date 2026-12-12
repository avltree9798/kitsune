"""The local connection hub: which sockets in *this process* are subscribed to which channel."""

from __future__ import annotations

from typing import Any


class Hub:
    def __init__(self) -> None:
        self.sockets: dict[str, Any] = {}                          # socket_id -> WebSocket
        self.subscriptions: dict[str, set[str]] = {}               # channel -> socket ids
        self.members: dict[str, dict[str, dict[str, Any]]] = {}    # presence channel -> socket_id -> member

    def add(self, socket_id: str, ws: Any) -> None:
        self.sockets[socket_id] = ws

    def subscribe(self, socket_id: str, channel: str) -> None:
        self.subscriptions.setdefault(channel, set()).add(socket_id)

    def unsubscribe(self, socket_id: str, channel: str) -> None:
        subs = self.subscriptions.get(channel)
        if subs:
            subs.discard(socket_id)
            if not subs:
                del self.subscriptions[channel]

    def remove(self, socket_id: str) -> list[str]:
        """Forget a socket; returns the channels it was on."""
        gone = [c for c, ids in self.subscriptions.items() if socket_id in ids]
        for c in gone:
            self.unsubscribe(socket_id, c)
        self.sockets.pop(socket_id, None)
        return gone

    async def deliver(self, channel: str, message: dict[str, Any], exclude: str | None = None) -> int:
        """Send to every local subscriber (except ``exclude``); sockets that fail are dropped. Returns how many received it."""
        sent = 0
        for socket_id in list(self.subscriptions.get(channel, ())):
            if socket_id == exclude:
                continue
            ws = self.sockets.get(socket_id)
            try:
                await ws.send_json(message)
                sent += 1
            except Exception:
                self.remove(socket_id)
        return sent
