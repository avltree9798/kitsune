from kitsune.foundation.provider import ServiceProvider
from kitsune.notifications.database import DatabaseNotification
from kitsune.notifications.manager import (
    DatabaseChannel, LogChannel, MailChannel, NotificationFailed, NotificationFake, NotificationSender, NotificationSending,
    NotificationSent, SendQueuedNotification,
)
from kitsune.notifications.message import MailMessage
from kitsune.notifications.notification import AnonymousNotifiable, Notifiable, Notification


class NotificationServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("notifications", lambda c: NotificationSender(c))
        self.app.alias("notifications", NotificationSender)


__all__ = [
    "AnonymousNotifiable", "DatabaseChannel", "DatabaseNotification", "LogChannel", "MailChannel", "MailMessage", "Notifiable",
    "Notification", "NotificationFailed", "NotificationFake", "NotificationSender", "NotificationSending", "NotificationSent",
    "NotificationServiceProvider", "SendQueuedNotification",
]
