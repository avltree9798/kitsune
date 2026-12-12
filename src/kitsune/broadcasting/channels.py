"""Channel names, authorisation callbacks and the broadcast-event contract."""

from __future__ import annotations

import inspect
import re
from typing import Any, Callable


class Channel:
    prefix = ""

    def __init__(self, name: str) -> None:
        self.name = f"{self.prefix}{name}"

    def __str__(self) -> str:
        return self.name


class PrivateChannel(Channel):
    prefix = "private-"


class PresenceChannel(Channel):
    prefix = "presence-"


def channel_kind(name: str) -> str:
    return "presence" if name.startswith("presence-") else "private" if name.startswith("private-") else "public"


_NAME = re.compile(r"^[A-Za-z0-9_.:\-]{1,200}$")


def valid_channel_name(name: Any) -> bool:
    return isinstance(name, str) and _NAME.match(name) is not None


class ChannelRegistry:
    """``Broadcast.channel("private-orders.{order_id}", callback)``. Placeholders become callback arguments."""

    def __init__(self) -> None:
        self._channels: list[tuple[re.Pattern[str], list[str], Callable[..., Any]]] = []

    def register(self, pattern: str, callback: Callable[..., Any]) -> None:
        names = re.findall(r"\{(\w+)\}", pattern)
        regex = re.escape(pattern)
        for n in names:
            regex = regex.replace(re.escape("{" + n + "}"), f"(?P<{n}>[^.:]+)")
        self._channels.append((re.compile(f"^{regex}$"), names, callback))

    async def authorise(self, name: str, user: Any) -> Any:
        """The callback's result (``True`` / member dict for presence) or ``False``. Guests and unknown channels are denied."""
        if channel_kind(name) == "public":
            return True
        if user is None:
            return False
        for regex, names, callback in self._channels:
            m = regex.match(name)
            if m:
                out = callback(user, *[m.group(n) for n in names])
                return (await out if inspect.isawaitable(out) else out) or False
        return False


def event_channels(event: Any) -> list[str]:
    channels = event.broadcast_on() if hasattr(event, "broadcast_on") else []
    return [str(c) for c in (channels if isinstance(channels, (list, tuple)) else [channels])]


def event_name(event: Any) -> str:
    return event.broadcast_as() if hasattr(event, "broadcast_as") else type(event).__name__


def event_payload(event: Any) -> dict[str, Any]:
    if hasattr(event, "broadcast_with"):
        return event.broadcast_with()
    return {k: v for k, v in vars(event).items() if not k.startswith("_")}
