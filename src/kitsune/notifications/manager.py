"""NotificationSender: runs a notification through each of its channels."""

from __future__ import annotations

import datetime as _dt
import inspect
from collections import UserList
import uuid
from typing import Any, Callable

from kitsune.notifications.message import MailMessage
from kitsune.notifications.notification import AnonymousNotifiable, Notification
from kitsune.queue.job import Job, JobSerialisationError, PendingDispatch, _decode, _encode
from kitsune.support.helpers import import_string


class NotificationSending:
    def __init__(self, notifiable: Any, notification: Notification, channel: str) -> None:
        self.notifiable, self.notification, self.channel = notifiable, notification, channel


class NotificationSent(NotificationSending):
    def __init__(self, notifiable: Any, notification: Notification, channel: str, response: Any = None) -> None:
        super().__init__(notifiable, notification, channel)
        self.response = response


class NotificationFailed(NotificationSending):
    def __init__(self, notifiable: Any, notification: Notification, channel: str, exception: BaseException) -> None:
        super().__init__(notifiable, notification, channel)
        self.exception = exception


def _app() -> Any:
    from kitsune.foundation.application import Application

    return Application.get_instance()


def _class_path(cls: type) -> str:
    if "<locals>" in cls.__qualname__:
        raise JobSerialisationError(f"{cls.__qualname__} is defined inside a function and cannot be queued.")
    return f"{cls.__module__}:{cls.__qualname__}"


class SendQueuedNotification(Job):
    """Queued form of a notification: the notification and notifiable travel as (class, JSON data / model key)."""

    def __init__(self, notifiable: Any, notification: Notification, channels: list[str] | None = None) -> None:
        self.tries = notification.tries
        self.notification_path = _class_path(type(notification))
        self.notification_data = _encode({k: v for k, v in vars(notification).items() if not k.startswith("_")})
        self.channels = channels
        if isinstance(notifiable, AnonymousNotifiable):
            self.anonymous = dict(notifiable.routes)
            self.notifiable = None
        else:
            self.anonymous = None
            self.notifiable = notifiable

    async def handle(self) -> None:
        cls = import_string(self.notification_path)
        if not (inspect.isclass(cls) and issubclass(cls, Notification)):
            raise JobSerialisationError("Refusing to load a non-Notification class from a queued payload.")
        notification = cls.__new__(cls)
        for k, v in (await _decode(self.notification_data)).items():
            setattr(notification, k, v)
        notifiable = self.notifiable
        if notifiable is None:
            notifiable = AnonymousNotifiable()
            notifiable.routes = dict(self.anonymous or {})
        await _app().make("notifications").send_now(notifiable, notification, self.channels)


class NotificationSender:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._custom: dict[str, Any] = {}

    def extend(self, name: str, channel: Any) -> None:
        """Register a custom channel: any object with ``async send(notifiable, notification)``."""
        self._custom[name] = channel

    # -- API ---------------------------------------------------------------------------------------------------------------
    def route(self, channel: str, route: Any) -> AnonymousNotifiable:
        return AnonymousNotifiable().route(channel, route)

    async def send(self, notifiables: Any, notification: Notification) -> None:
        """Queue the notification if it asks to be queued, otherwise send it now."""
        for notifiable in self._as_list(notifiables):
            if notification.should_queue:
                job = SendQueuedNotification(notifiable, notification)
                pending = PendingDispatch(job)
                if notification.queue:
                    pending.on_queue(notification.queue)
                if notification.connection:
                    pending.on_connection(notification.connection)
                if notification.delay is not None:
                    pending.delay(notification.delay)
                await pending
            else:
                await self.send_now(notifiable, notification)

    async def send_now(self, notifiables: Any, notification: Notification, channels: list[str] | None = None) -> None:
        for notifiable in self._as_list(notifiables):
            for channel in channels or notification.via(notifiable):
                await self._send_via(notifiable, notification, channel)

    @staticmethod
    def _as_list(notifiables: Any) -> list[Any]:
        return list(notifiables) if isinstance(notifiables, (list, tuple, UserList)) else [notifiables]

    async def _send_via(self, notifiable: Any, notification: Notification, channel: Any) -> None:
        events = self.app.make("events")
        name = channel if isinstance(channel, str) else getattr(channel, "name", type(channel).__name__)
        results = await events.dispatch(NotificationSending(notifiable, notification, name))
        if any(r is False for r in results):
            return
        try:
            response = await self._driver(channel).send(notifiable, notification)
        except Exception as exc:
            await events.dispatch(NotificationFailed(notifiable, notification, name, exc))
            raise
        await events.dispatch(NotificationSent(notifiable, notification, name, response))

    def _driver(self, channel: Any) -> Any:
        if not isinstance(channel, str):
            return channel() if inspect.isclass(channel) else channel
        if channel in self._custom:
            return self._custom[channel]
        builtin = {"mail": MailChannel, "database": DatabaseChannel, "log": LogChannel, "broadcast": BroadcastChannel}
        if channel in ("slack", "vonage", "twilio", "webhook"):
            from kitsune.notifications import http_channels

            builtin.update(slack=http_channels.SlackChannel, vonage=http_channels.VonageChannel, twilio=http_channels.TwilioChannel, webhook=http_channels.WebhookChannel)
        if channel not in builtin:
            raise ValueError(f"Notification channel [{channel}] is not defined.")
        return builtin[channel](self.app)

    def fake(self) -> "NotificationFake":
        fake = NotificationFake()
        self.app.instance("notifications", fake)
        return fake


# ---------------------------------------------------------------------------------------------------------------------
class MailChannel:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        route = notifiable.route_notification_for("mail")
        if not route:
            return None
        message = notification.to_mail(notifiable)  # type: ignore[attr-defined]
        mailable = message.to_mailable(self.app.make("config").get("app.name", "")) if isinstance(message, MailMessage) else message
        return await self.app.make("mail").to(route).send(mailable)


class DatabaseChannel:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        from kitsune.notifications.database import DatabaseNotification

        data = notification.to_database(notifiable)
        if not isinstance(data, dict):
            raise TypeError("to_database() must return a dict.")
        now = _dt.datetime.now().replace(microsecond=0)
        return await DatabaseNotification.create({
            "id": uuid.uuid4().hex, "type": _class_path(type(notification)), "notifiable_type": _class_path(type(notifiable)),
            "notifiable_id": str(notifiable.get_key()), "data": data, "read_at": None, "created_at": now, "updated_at": now,
        })


class LogChannel:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        payload = notification.to_log(notifiable) if hasattr(notification, "to_log") else notification.to_array(notifiable)  # type: ignore[attr-defined]
        self.app.make("log").info(f"Notification {type(notification).__name__}", payload if isinstance(payload, dict) else {"message": str(payload)})
        return payload


class BroadcastChannel:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def send(self, notifiable: Any, notification: Notification) -> Any:
        data = notification.to_broadcast(notifiable) if hasattr(notification, "to_broadcast") else notification.to_array(notifiable)  # type: ignore[attr-defined]
        key = notifiable.get_key() if hasattr(notifiable, "get_key") else "anonymous"
        channel = f"private-{type(notifiable).__name__.lower()}.{key}"
        await self.app.make("broadcast").send(channel, f"notification.{type(notification).__name__}", data)
        return data


# ---------------------------------------------------------------------------------------------------------------------
class NotificationFake(NotificationSender):
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def route(self, channel: str, route: Any) -> AnonymousNotifiable:
        return AnonymousNotifiable().route(channel, route)

    async def send(self, notifiables: Any, notification: Notification) -> None:
        for n in self._as_list(notifiables):
            self.sent.append({"notifiable": n, "notification": notification})

    async def send_now(self, notifiables: Any, notification: Notification, channels: list[str] | None = None) -> None:
        await self.send(notifiables, notification)

    def sent_to(self, notifiable: Any, cls: type[Notification]) -> list[Notification]:
        return [e["notification"] for e in self.sent if e["notifiable"] is notifiable and isinstance(e["notification"], cls)]

    def assert_sent_to(self, notifiable: Any, cls: type[Notification], callback: Callable[[Notification], bool] | None = None) -> None:
        found = [n for n in self.sent_to(notifiable, cls) if callback is None or callback(n)]
        assert found, f"The expected [{cls.__name__}] notification was not sent."

    def assert_sent_times(self, cls: type[Notification], times: int) -> None:
        count = len([e for e in self.sent if isinstance(e["notification"], cls)])
        assert count == times, f"[{cls.__name__}] was sent {count} times, expected {times}."

    def assert_not_sent_to(self, notifiable: Any, cls: type[Notification]) -> None:
        assert not self.sent_to(notifiable, cls), f"[{cls.__name__}] was unexpectedly sent."

    def assert_nothing_sent(self) -> None:
        assert not self.sent, f"{len(self.sent)} notifications were sent unexpectedly."
