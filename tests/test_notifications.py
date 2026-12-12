"""Notifications: mail/database/log/custom channels, read state, queueing, on-demand routes, events and the fake."""
import email
import logging
from email import policy

import pytest

from kitsune.facades import Notification as NotificationFacade
from kitsune.notifications import (
    AnonymousNotifiable, DatabaseNotification, MailMessage, Notification, NotificationFailed, NotificationSending, NotificationSent,
)
from kitsune.queue import Worker
from app.models.user import User

CHANNEL_LOG: list = []


class InvoicePaid(Notification):
    def __init__(self, invoice_id, amount="9.99"):
        self.invoice_id, self.amount = invoice_id, amount

    def via(self, notifiable):
        return ["mail", "database", "log"]

    def to_mail(self, notifiable):
        return (MailMessage().subject(f"Invoice {self.invoice_id} paid").greeting(f"Hi {notifiable.name}!")
                .line(f"We received {self.amount}.").action("View invoice", f"https://example.com/i/{self.invoice_id}").line("Thanks <b>!</b>"))

    def to_array(self, notifiable):
        return {"invoice": self.invoice_id, "amount": self.amount}


class MailOnly(InvoicePaid):
    def via(self, notifiable):
        return ["mail"]

    def to_mail(self, notifiable):
        return MailMessage().subject("Guest").line("hi")


class QueuedMail(MailOnly):
    should_queue = True


class OnlyDb(Notification):
    def to_array(self, notifiable):
        return {"hello": "db"}


class Queued(Notification):
    should_queue = True
    queue = "notes"

    def __init__(self, text):
        self.text = text

    def via(self, notifiable):
        return ["database"]

    def to_array(self, notifiable):
        return {"text": self.text}


class SmsChannel:
    async def send(self, notifiable, notification):
        CHANNEL_LOG.append((notifiable.route_notification_for("sms"), notification.to_sms(notifiable)))
        return "ok"


class Texty(Notification):
    def via(self, notifiable):
        return [SmsChannel, "pager"]

    def to_sms(self, notifiable):
        return "ding"


class PagerChannel:
    async def send(self, notifiable, notification):
        CHANNEL_LOG.append(("pager", notification.to_array(notifiable)))


class Failing(Notification):
    def via(self, notifiable):
        return ["boom"]


class Boom:
    async def send(self, notifiable, notification):
        raise RuntimeError("channel is down")


@pytest.fixture(autouse=True)
def reset():
    CHANNEL_LOG.clear()


@pytest.fixture
async def ann(app, client):
    app.make("config").set("mail.default", "array")
    return await User.create({"name": "Ann", "email": "ann@example.com", "password": "x"})


async def test_mail_database_and_log_channels(app, ann, caplog):
    await ann.notify(InvoicePaid(7))
    msg, recipients = app.make("mail").mailer().transport.messages[0]
    parsed = email.message_from_bytes(msg.as_bytes(), policy=policy.default)
    assert recipients == ["ann@example.com"] and parsed["Subject"] == "Invoice 7 paid"
    html = parsed.get_body(("html",)).get_content()
    assert "<h1>Hi Ann!</h1>" in html and 'href="https://example.com/i/7"' in html and "Thanks &lt;b&gt;!&lt;/b&gt;" in html and "Regards," in html
    stored = (await ann.notifications())[0]
    assert stored.data == {"invoice": 7, "amount": "9.99"} and stored.type.endswith(":InvoicePaid") and stored.is_unread
    assert stored.notifiable_id == str(ann.id) and len(stored.id) == 32


async def test_read_and_unread_state(app, ann):
    for i in range(3):
        await ann.notify(OnlyDb())
    assert len(await ann.unread_notifications()) == 3 and len(await ann.read_notifications()) == 0
    first = (await ann.unread_notifications())[0]
    await first.mark_as_read()
    await first.mark_as_read()                                                        # idempotent
    assert first.is_read and len(await ann.unread_notifications()) == 2 and len(await ann.read_notifications()) == 1
    await first.mark_as_unread()
    await first.mark_as_unread()
    assert len(await ann.unread_notifications()) == 3
    assert await ann.mark_notifications_as_read() == 3 and len(await ann.unread_notifications()) == 0
    assert await DatabaseNotification.unread().count() == 0 and await DatabaseNotification.read().count() == 3
    other = await User.create({"name": "Bo", "email": "bo@example.com", "password": "x"})
    assert len(await other.notifications()) == 0                                       # notifications are per notifiable


async def test_queued_notifications_are_delivered_by_a_worker(app, ann):
    app.make("config").set("queue.default", "memory")
    await ann.notify(Queued("later"))
    assert await app.make("queue").size("notes") == 1 and len(await ann.notifications()) == 0
    await Worker(app).run(queues=["notes"], stop_when_empty=True, sleep=0.01)
    assert [n.data for n in await ann.notifications()] == [{"text": "later"}]
    await ann.notify_now(Queued("now"))
    assert len(await ann.notifications()) == 2


async def test_on_demand_notifications_and_routes(app, ann):
    app.make("config").set("queue.default", "memory")

    anon = NotificationFacade.route("mail", "guest@example.com")
    assert isinstance(anon, AnonymousNotifiable) and anon.route_notification_for("sms") is None
    await anon.notify(MailOnly(1))
    assert app.make("mail").mailer().transport.messages[-1][1] == ["guest@example.com"]

    await NotificationFacade.route("mail", "q@example.com").notify(QueuedMail(2))
    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    assert app.make("mail").mailer().transport.messages[-1][1] == ["q@example.com"]


async def test_custom_channels_routes_and_extension(app, ann):
    class Phone:
        def route_notification_for(self, channel):
            return "+15550100" if channel == "sms" else None

    app.make("notifications").extend("pager", PagerChannel())
    await app.make("notifications").send_now(Phone(), Texty())
    assert CHANNEL_LOG == [("+15550100", "ding"), ("pager", {})]
    method_user = type("U2", (), {"route_notification_for_sms": lambda self: "+1999", "email": "z@example.com"})()
    from kitsune.notifications import Notifiable

    assert Notifiable.route_notification_for(method_user, "sms") == "+1999" and Notifiable.route_notification_for(method_user, "mail") == "z@example.com"
    with pytest.raises(ValueError, match="not defined"):
        await ann.notify(Failing())                                                    # "boom" isn't registered
    app.make("notifications").extend("boom", Boom())
    with pytest.raises(RuntimeError, match="channel is down"):
        await ann.notify(Failing())


async def test_events_can_veto_and_report(app, ann):
    seen = []
    events = app.make("events")
    events.listen(NotificationSent, lambda e: seen.append(("sent", e.channel)))
    events.listen(NotificationFailed, lambda e: seen.append(("failed", e.channel, str(e.exception))))
    await ann.notify(OnlyDb())
    app.make("notifications").extend("boom", Boom())
    with pytest.raises(RuntimeError):
        await ann.notify(Failing())
    assert ("sent", "database") in seen and ("failed", "boom", "channel is down") in seen
    events.listen(NotificationSending, lambda e: False)
    before = len(await ann.notifications())
    await ann.notify(OnlyDb())
    assert len(await ann.notifications()) == before                                    # a listener returning False cancelled it


async def test_mail_channel_skips_notifiables_without_an_address(app, ann):
    class Anonymous:
        def route_notification_for(self, channel):
            return None

    await app.make("notifications").send_now(Anonymous(), InvoicePaid(1), ["mail"])
    assert app.make("mail").mailer().transport.messages == []
    assert ann.route_notification_for("nothing") is None


async def test_notify_many_and_collections(app, ann):
    bo = await User.create({"name": "Bo", "email": "bo@example.com", "password": "x"})
    await app.make("notifications").send([ann, bo], OnlyDb())
    await app.make("notifications").send(await User.all(), OnlyDb())
    assert len(await ann.notifications()) == 2 and len(await bo.notifications()) == 2


def test_mail_message_markdown_levels_and_defaults():
    plain = MailMessage().line("one").to_markdown("App")
    assert plain.startswith("# Hello!") and plain.endswith("Regards,\nApp")
    err = MailMessage().error().to_markdown("App")
    assert err.startswith("# Whoops!") and MailMessage().success()._level == "success"
    custom = MailMessage().greeting("Hey").salutation("Cheers").action("Go", "https://x.io").to_markdown("App")
    assert "# Hey" in custom and "[Go](https://x.io){button}" in custom and custom.endswith("Cheers")
    m = MailMessage().subject("S").from_("f@example.com").cc("c@example.com").bcc("b@example.com").reply_to("r@example.com").attach_data("x", "x.txt")
    mailable = m.to_mailable("App")
    env = mailable.envelope()
    assert env.subject == "S" and env.cc == ["c@example.com"] and env.bcc == ["b@example.com"] and mailable.attachments()[0].name == "x.txt"


async def test_notification_fake_records_and_asserts(app, ann):
    fake = NotificationFacade.fake()
    await ann.notify(InvoicePaid(1))
    await ann.notify_now(OnlyDb())
    await app.make("notifications").send([ann], OnlyDb())
    fake.assert_sent_to(ann, InvoicePaid, lambda n: n.invoice_id == 1)
    fake.assert_sent_times(OnlyDb, 2)
    fake.assert_not_sent_to(ann, Queued)
    assert isinstance(fake.route("mail", "x@y.zz"), AnonymousNotifiable) and fake.sent_to(ann, OnlyDb)
    for failing in (lambda: fake.assert_sent_to(ann, Queued), lambda: fake.assert_sent_times(OnlyDb, 5),
                    lambda: fake.assert_not_sent_to(ann, InvoicePaid), lambda: fake.assert_nothing_sent()):
        with pytest.raises(AssertionError):
            failing()
