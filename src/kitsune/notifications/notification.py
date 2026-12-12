"""The Notification base class, notifiable mixin and on-demand notifiables."""

from __future__ import annotations

from typing import Any



class Notification:
    """Subclass and implement ``via`` plus one ``to_*`` method per channel::

        class InvoicePaid(Notification):
            def __init__(self, invoice_id): self.invoice_id = invoice_id
            def via(self, notifiable): return ["mail", "database"]
            def to_mail(self, notifiable): return MailMessage().subject("Paid").line("Thanks!")
            def to_database(self, notifiable): return {"invoice": self.invoice_id}
    """

    should_queue: bool = False
    queue: str | None = None
    connection: str | None = None
    delay: Any = None
    tries: int = 3

    def via(self, notifiable: Any) -> list[Any]:
        return ["database"]

    def to_array(self, notifiable: Any) -> dict[str, Any]:
        return {}

    def to_database(self, notifiable: Any) -> dict[str, Any]:
        return self.to_array(notifiable)


class AnonymousNotifiable:
    """``Notification.route("mail", "guest@example.com").notify(...)``: notify an address with no stored user."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}

    def route(self, channel: str, route: Any) -> "AnonymousNotifiable":
        self.routes[channel] = route
        return self

    def route_notification_for(self, channel: str) -> Any:
        return self.routes.get(channel)

    async def notify(self, notification: Notification) -> None:
        from kitsune.foundation.application import Application

        await Application.get_instance().make("notifications").send(self, notification)


class Notifiable:
    """Mixin for models: ``class User(Notifiable, Authenticatable, Model)``."""

    async def notify(self, notification: Notification) -> None:
        from kitsune.foundation.application import Application

        await Application.get_instance().make("notifications").send(self, notification)

    async def notify_now(self, notification: Notification) -> None:
        from kitsune.foundation.application import Application

        await Application.get_instance().make("notifications").send_now(self, notification)

    def route_notification_for(self, channel: str) -> Any:
        method = getattr(self, f"route_notification_for_{channel}", None)
        if method is not None:
            return method()
        if channel == "mail":
            return getattr(self, "email", None)
        if channel in ("vonage", "twilio"):
            return getattr(self, "phone_number", None)
        return None

    def _notifications_query(self) -> Any:
        from kitsune.notifications.database import DatabaseNotification

        return (DatabaseNotification.where("notifiable_type", f"{type(self).__module__}:{type(self).__qualname__}")
                .where("notifiable_id", str(self.get_key())))  # type: ignore[attr-defined]

    async def notifications(self) -> Any:
        return await self._notifications_query().order_by("created_at", "desc").order_by("id", "desc").get()

    async def unread_notifications(self) -> Any:
        return await self._notifications_query().where_null("read_at").order_by("created_at", "desc").get()

    async def read_notifications(self) -> Any:
        return await self._notifications_query().where_not_null("read_at").order_by("created_at", "desc").get()

    async def mark_notifications_as_read(self) -> int:
        import datetime as _dt

        return await self._notifications_query().where_null("read_at").update({"read_at": _dt.datetime.now().replace(microsecond=0)})
