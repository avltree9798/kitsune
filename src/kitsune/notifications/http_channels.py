"""Notification channels that call an HTTP API: Slack, Vonage and Twilio SMS, and a signed generic webhook."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import httpx

from kitsune.notifications.notification import Notification


class ChannelError(Exception):
    """A provider rejected the notification."""

    def __init__(self, provider: str, detail: str) -> None:
        super().__init__(f"{provider}: {detail}")
        self.provider, self.detail = provider, detail


class _HttpChannel:
    provider = "channel"

    def __init__(self, app: Any, client: httpx.AsyncClient | None = None, timeout: float = 15) -> None:
        self.app, self._client, self.timeout = app, client, timeout

    def _services(self, name: str) -> dict[str, Any]:
        return self.app.make("config").get(f"services.{name}", {}) or {}

    async def _post(self, url: str, **kwargs: Any) -> httpx.Response:
        if self._client is not None:
            return await self._client.post(url, **kwargs)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            return await client.post(url, **kwargs)


# ---- Slack -------------------------------------------------------------------------------------------------------------------------------
class SlackMessage:
    """Slack's Block Kit, fluently: ``SlackMessage().text("Deployed").header_block("Release").section_block("*v1.2*").divider_block()``."""

    def __init__(self, text: str = "") -> None:
        self._text = text
        self._username: str | None = None
        self._icon_emoji: str | None = None
        self._icon_url: str | None = None
        self._channel: str | None = None
        self._blocks: list[dict[str, Any]] = []
        self._attachments: list[dict[str, Any]] = []
        self._unfurl_links: bool | None = None
        self._thread_ts: str | None = None

    def text(self, text: str) -> "SlackMessage":
        self._text = text
        return self

    content = text

    def from_(self, username: str, emoji: str | None = None) -> "SlackMessage":
        self._username, self._icon_emoji = username, emoji
        return self

    def icon_url(self, url: str) -> "SlackMessage":
        self._icon_url = url
        return self

    def to(self, channel: str) -> "SlackMessage":
        self._channel = channel
        return self

    def unfurl_links(self, enabled: bool = True) -> "SlackMessage":
        self._unfurl_links = enabled
        return self

    def thread(self, timestamp: str) -> "SlackMessage":
        self._thread_ts = timestamp
        return self

    def attachment(self, **fields: Any) -> "SlackMessage":
        self._attachments.append(fields)
        return self

    # -- blocks ----------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _text_object(text: str, markdown: bool = True) -> dict[str, Any]:
        return {"type": "mrkdwn" if markdown else "plain_text", "text": text, **({} if markdown else {"emoji": True})}

    def header_block(self, text: str) -> "SlackMessage":
        self._blocks.append({"type": "header", "text": self._text_object(text, False)})
        return self

    def section_block(self, text: str | None = None, fields: list[str] | None = None, accessory: dict[str, Any] | None = None) -> "SlackMessage":
        block: dict[str, Any] = {"type": "section"}
        if text is not None:
            block["text"] = self._text_object(text)
        if fields:
            block["fields"] = [self._text_object(f) for f in fields]
        if accessory:
            block["accessory"] = accessory
        self._blocks.append(block)
        return self

    def divider_block(self) -> "SlackMessage":
        self._blocks.append({"type": "divider"})
        return self

    def context_block(self, *elements: str) -> "SlackMessage":
        self._blocks.append({"type": "context", "elements": [self._text_object(e) for e in elements]})
        return self

    def image_block(self, url: str, alt: str = "", title: str | None = None) -> "SlackMessage":
        self._blocks.append({"type": "image", "image_url": url, "alt_text": alt, **({"title": self._text_object(title, False)} if title else {})})
        return self

    def actions_block(self, *buttons: tuple[str, str]) -> "SlackMessage":
        """Each button is ``(label, url)``."""
        self._blocks.append({"type": "actions", "elements": [{"type": "button", "text": self._text_object(label, False), "url": url} for label, url in buttons]})
        return self

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": self._text}
        for key, value in (("username", self._username), ("icon_emoji", self._icon_emoji), ("icon_url", self._icon_url), ("channel", self._channel),
                           ("unfurl_links", self._unfurl_links), ("thread_ts", self._thread_ts)):
            if value is not None:
                payload[key] = value
        if self._blocks:
            payload["blocks"] = self._blocks
        if self._attachments:
            payload["attachments"] = self._attachments
        return payload


class SlackChannel(_HttpChannel):
    """Route ``slack`` to an incoming-webhook URL (``https://hooks.slack.com/...``) or, with a bot token configured, to a channel id/name."""

    provider = "Slack"

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        route = notifiable.route_notification_for("slack")
        if not route:
            return None
        message = notification.to_slack(notifiable)  # type: ignore[attr-defined]
        message = SlackMessage(message) if isinstance(message, str) else message
        payload = message.to_payload()
        if isinstance(route, str) and route.startswith("https://"):
            response = await self._post(route, json=payload)
            if response.status_code >= 300 or response.text.strip() not in ("ok", ""):
                raise ChannelError(self.provider, f"{response.status_code} {response.text[:200]}")
            return response
        token = self._services("slack").get("notifications", {}).get("bot_user_oauth_token")
        if not token:
            raise ChannelError(self.provider, "the route is a channel, but services.slack.notifications.bot_user_oauth_token is not configured")
        payload["channel"] = payload.get("channel") or route
        response = await self._post("https://slack.com/api/chat.postMessage", json=payload, headers={"Authorization": f"Bearer {token}"})
        body = response.json() if response.content else {}
        if response.status_code >= 300 or not body.get("ok"):
            raise ChannelError(self.provider, body.get("error") or f"HTTP {response.status_code}")
        return body


# ---- SMS ---------------------------------------------------------------------------------------------------------------------------------
class SmsMessage:
    def __init__(self, content: str = "") -> None:
        self._content, self._from = content, None

    def content(self, content: str) -> "SmsMessage":
        self._content = content
        return self

    def from_(self, sender: str) -> "SmsMessage":
        self._from = sender
        return self


VonageMessage = TwilioMessage = SmsMessage


class VonageChannel(_HttpChannel):
    provider = "Vonage"

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        to = notifiable.route_notification_for("vonage")
        if not to:
            return None
        message = notification.to_vonage(notifiable)  # type: ignore[attr-defined]
        message = SmsMessage(message) if isinstance(message, str) else message
        config = self._services("vonage")
        sender = message._from or config.get("sms_from")
        if not sender:
            raise ChannelError(self.provider, "no sender: set services.vonage.sms_from or call from_() on the message")
        response = await self._post("https://rest.nexmo.com/sms/json", data={"api_key": config.get("key"), "api_secret": config.get("secret"), "from": sender,
                                                                                "to": str(to).lstrip("+"), "text": message._content, "type": "unicode"})
        body = response.json() if response.content else {}
        failed = [m for m in body.get("messages", []) if str(m.get("status")) != "0"]
        if response.status_code >= 300 or failed or not body.get("messages"):
            raise ChannelError(self.provider, (failed[0].get("error-text") if failed else None) or f"HTTP {response.status_code}")
        return body


class TwilioChannel(_HttpChannel):
    provider = "Twilio"

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        to = notifiable.route_notification_for("twilio")
        if not to:
            return None
        message = notification.to_twilio(notifiable)  # type: ignore[attr-defined]
        message = SmsMessage(message) if isinstance(message, str) else message
        config = self._services("twilio")
        sender = message._from or config.get("from")
        if not sender:
            raise ChannelError(self.provider, "no sender: set services.twilio.from or call from_() on the message")
        response = await self._post(f"https://api.twilio.com/2010-04-01/Accounts/{config.get('sid')}/Messages.json", auth=(config.get("sid", ""), config.get("token", "")),
                                    data={"To": str(to), "From": sender, "Body": message._content})
        body = response.json() if response.content else {}
        if response.status_code >= 300:
            raise ChannelError(self.provider, body.get("message") or f"HTTP {response.status_code}")
        return body


# ---- generic webhook ---------------------------------------------------------------------------------------------------------------------
class WebhookMessage:
    """``WebhookMessage({"order": 1}).header("X-Source", "shop").secret("s3cret")``; the body is signed with HMAC-SHA256 so receivers can verify it."""

    def __init__(self, data: Any = None) -> None:
        self._data, self._headers, self._secret, self._url = data if data is not None else {}, {}, None, None

    def data(self, data: Any) -> "WebhookMessage":
        self._data = data
        return self

    def header(self, name: str, value: str) -> "WebhookMessage":
        self._headers[name] = value
        return self

    def secret(self, secret: str) -> "WebhookMessage":
        self._secret = secret
        return self

    def url(self, url: str) -> "WebhookMessage":
        self._url = url
        return self


def sign_webhook(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


class WebhookChannel(_HttpChannel):
    """Headers sent: ``X-Kitsune-Timestamp`` and ``X-Kitsune-Signature: sha256=HMAC(secret, timestamp + "." + body)`` (reject old timestamps to stop replays)."""

    provider = "Webhook"

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        route = notifiable.route_notification_for("webhook")
        message = notification.to_webhook(notifiable)  # type: ignore[attr-defined]
        message = message if isinstance(message, WebhookMessage) else WebhookMessage(message)
        url = message._url or route
        if not url:
            return None
        if not str(url).startswith(("https://", "http://")):
            raise ChannelError(self.provider, "the webhook URL must be http(s)")
        body = json.dumps(message._data, separators=(",", ":"), default=str).encode()
        headers = {"Content-Type": "application/json", **message._headers}
        if message._secret:
            stamp = str(int(time.time()))
            headers["X-Kitsune-Timestamp"] = stamp
            headers["X-Kitsune-Signature"] = "sha256=" + sign_webhook(message._secret, stamp, body)
        response = await self._post(str(url), content=body, headers=headers)
        if response.status_code >= 300:
            raise ChannelError(self.provider, f"HTTP {response.status_code}")
        return response
