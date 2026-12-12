"""Remaining edge cases across mail, notifications, routing, events, queueing, broadcasting and the console."""
import io
import os

import pytest

from kitsune.console.command import Output
from kitsune.console.installer import create_project
from kitsune.facades import Route
from kitsune.foundation import Application
from kitsune.mail import Attachment, Content, Envelope, Mailable
from kitsune.mail.message import address
from kitsune.notifications import Notification
from kitsune.notifications.manager import SendQueuedNotification
from kitsune.queue import Job
from kitsune.queue.job import JobSerialisationError
from app.models.user import User

LOG = []


class HtmlMail(Mailable):
    def content(self):
        return Content(html="<p>Hi</p>")


# ---- mail ------------------------------------------------------------------------------------------------------------------------------------------
async def test_mailable_fluent_api_and_assembly(app, tmp_path):
    attachment_file = tmp_path / "report.csv"
    attachment_file.write_text("a,b\n")
    mailable = (HtmlMail().to("a@example.com", ["b@example.com"]).cc("c@example.com").bcc("d@example.com").subject("Fluent")
                .from_(("Boss", "boss@example.com")).reply_to("reply@example.com").attach(str(attachment_file)).attach(str(attachment_file), "renamed.csv", "text/csv")
                .attach_data("x", "x.txt").with_({"k": 1}))
    assembled = mailable.assemble(app.make("view"), {})
    assert assembled.subject == "Fluent" and assembled.html == "<p>Hi</p>" and assembled.text == "Hi" and assembled.to == ["a@example.com", "b@example.com"]
    assert [a.name for a in assembled.attachments] == ["report.csv", "renamed.csv", "x.txt"] and assembled.attachments[0].mime == "text/csv" and assembled.attachments[1].mime == "text/csv"
    mime = assembled.to_mime()
    assert mime["Reply-To"] == "reply@example.com" and mime["Cc"] == "c@example.com" and "Boss" in mime["From"] and mime["To"] == "a@example.com, b@example.com"
    with pytest.raises(ValueError, match="has no content"):
        Mailable().subject("empty").assemble(app.make("view"), {})
    odd = tmp_path / "blob.unknownext123"
    odd.write_bytes(b"\x00")
    assert Attachment.from_path(str(odd)).mime == "application/octet-stream" and Attachment.from_path(str(odd), "n.bin", "x/y").mime == "x/y"
    assert address(("N", "n@example.com")).startswith("N")


async def test_pending_mail_builders_and_the_mail_manager(app, client):
    manager = app.make("mail")
    pending = manager.to("a@example.com").cc("c@example.com").bcc("b@example.com").mailer("array")
    assert pending._cc == "c@example.com" and pending._bcc == "b@example.com" and pending._mailer == "array" and pending.to("z@example.com")._to == "z@example.com"
    assert manager.cc("c@example.com")._cc == "c@example.com" and manager.bcc("b@example.com")._bcc == "b@example.com"


def test_markdown_drops_unsafe_links():
    from kitsune.mail.markdown import render_markdown_mail

    html, text = render_markdown_mail("[bad](javascript:alert(1)) and [good](https://example.com/x?a=1&b=2) and *em*", "App")
    assert "javascript" not in html and "bad" in html and 'href="https://example.com/x?a=1&amp;b=2"' in html and "<em>em</em>" in html


# ---- notifications ---------------------------------------------------------------------------------------------------------------------------------
class Pinged(Notification):
    connection = "memory"
    queue = "pings"
    delay = 0
    should_queue = True

    def via(self, notifiable):
        return ["database"]

    def to_array(self, notifiable):
        return {"ping": 1}


class BadDatabase(Notification):
    def via(self, notifiable):
        return ["database"]

    def to_database(self, notifiable):
        return "not a dict"


class Broadcasting(Notification):
    def via(self, notifiable):
        return ["broadcast"]

    def to_array(self, notifiable):
        return {"b": 1}


class WithBroadcast(Broadcasting):
    def to_broadcast(self, notifiable):
        return {"custom": True}


async def test_notification_queue_options_and_channel_errors(app, client):
    from kitsune.queue import Worker

    app.make("config").set("queue.default", "memory")
    user = await User.create({"name": "N", "email": "n@example.com", "password": "x"})
    await user.notify(Pinged())
    assert await app.make("queue").size("pings", "memory") == 1
    await Worker(app).run("memory", ["pings"], 0.01, stop_when_empty=True)
    assert len(await user.notifications()) == 1
    with pytest.raises(TypeError, match="must return a dict"):
        await app.make("notifications").send_now(user, BadDatabase(), None)
    local = type("Local", (Notification,), {})
    local.__qualname__ = "f.<locals>.Local"
    with pytest.raises(JobSerialisationError, match="inside a function"):
        SendQueuedNotification(user, local())
    job = SendQueuedNotification(user, Pinged())
    job.notification_path = "os:getcwd"
    with pytest.raises(JobSerialisationError, match="non-Notification"):
        await job.handle()
    sent = []

    class Capture:
        async def send(self, channel, event, data):
            sent.append((channel, event, data))

    original = app.make
    app.make = lambda name, *a, **k: type("B", (), {"send": staticmethod(Capture().send)})() if name == "broadcast" else original(name, *a, **k)
    try:
        await app.make("notifications").send_now(user, Broadcasting(), None)
        await app.make("notifications").send_now(user, WithBroadcast(), None)
        await app.make("notifications").send_now(type("Anon", (), {})(), Broadcasting(), None)
    finally:
        app.make = original
    assert sent[0] == (f"private-user.{user.id}", "notification.Broadcasting", {"b": 1}) and sent[1][2] == {"custom": True} and sent[2][0] == "private-anon.anonymous"


# ---- routing verbs and registrars on the router itself -------------------------------------------------------------------------------------------------
def test_router_verbs_and_registrar_entry_points(app):
    router = app.make("router")
    before = len(router.routes)
    for verb in ("put", "patch", "delete", "options"):
        route = getattr(router, verb)("/verb-" + verb, lambda: "x")
        assert route.methods[0] == verb.upper()
    assert set(router.any("/verb-any", lambda: "x").methods) >= {"GET", "POST", "PUT", "DELETE"}
    assert router.permanent_redirect("/old-perm", "/new").uri == "/old-perm"
    assert router.name("n.").prefix("pfx").middleware("web").without_middleware("csrf").controller(object)._attrs["prefix"] == "pfx"
    assert len(router.routes) > before


async def test_route_action_returning_awaitable_through_a_websocket(app, client):
    async def handler(ws):
        await ws.accept()
        await ws.send_text("hi")

    Route.websocket("/awaited", handler)
    async with client.websocket("/awaited") as ws:
        assert await ws.receive_text() == "hi"


# ---- events -------------------------------------------------------------------------------------------------------------------------------------------------
async def test_event_subscribers_and_fake_assertions(app):
    from kitsune.events.dispatcher import Dispatcher

    seen = []

    class Subscriber:
        def subscribe(self, events):
            events.listen("sub.event", lambda *a: seen.append(a))

    app.make("events").subscribe(Subscriber)
    app.make("events").subscribe(Subscriber())
    bare = Dispatcher(None)
    bare.subscribe(Subscriber)
    await app.make("events").dispatch("sub.event", 1)
    assert seen == [(1,), (1,)]
    from kitsune.events.dispatcher import EventFake

    fake = EventFake()
    await fake.dispatch("thing")
    fake.assert_dispatched("thing")
    fake.assert_dispatched("thing", times=1)
    with pytest.raises(AssertionError):
        fake.assert_dispatched("thing", times=2)


# ---- a provider that does nothing, application ASGI oddities -----------------------------------------------------------------------------------------------
async def test_unknown_asgi_scopes_and_lifespan_noise_are_ignored(tmp_path):
    app = Application.configure(tmp_path / "asgi").with_config({"session.driver": "array"}).create()
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "websocket.connect"}

    await app({"type": "mystery"}, receive, send)
    messages = [{"type": "lifespan.noise"}, {"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

    async def lifespan_receive():
        return messages.pop(0)

    await app({"type": "lifespan"}, lifespan_receive, send)
    assert [m["type"] for m in sent] == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert app.make("url").to("https://elsewhere.test/x") == "https://elsewhere.test/x" and app.make("url").to("//cdn.test/x") == "//cdn.test/x"


# ---- console odds and ends ---------------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def project(tmp_path):
    path = create_project("odds", tmp_path)
    return Application.configure(path).with_config({"session.driver": "array", "app.env": "testing"}).create(), path


async def shok(app, *argv):
    out = Output(io.StringIO(), colour=False)
    code = await app.make("console").run(list(argv), out)
    return code, out.stream.getvalue()


async def test_console_odds_and_ends(project):
    from kitsune.console.command import Command

    app, path = project

    class Hidden(Command):
        signature = "hidden:cmd"
        hidden = True

        async def handle(self):
            return 0

    app.make("console").register(Hidden)
    assert "hidden:cmd" not in (await shok(app, "list"))[1]
    link = path / "app" / "models" / "link"
    link.symlink_to(path.parent)
    code, text = await shok(app, "make:model", "link/Escaped")
    assert code == 1 and "outside the project" in text and not (path.parent / "escaped.py").exists()
    assert (await shok(app, "make:migration", "do_something_odd"))[0] == 0                       # a name matching no create/alter pattern is just a blank migration
    assert (await shok(app, "make:migration", "x", "--model=app.models.nope.Nope"))[0] == 1
    assert (await shok(app, "migrate:diff", "x", "--model=app.models.nope.Nope"))[0] == 1
    code, text = await shok(app, "queue:work", "--stop-when-empty", "--sleep=0.01")
    assert code == 1
    app.make("config").set("queue.default", "memory")
    code, text = await shok(app, "queue:work", "--max-time=0.01", "--sleep=0.001")
    assert code == 0 and "Processing jobs from the queue." in text


async def test_schedule_work_stops_at_its_deadline(project, monkeypatch):
    app, _ = project
    import asyncio

    ran = []
    app.make("schedule").call(lambda: ran.append(1)).every_minute()
    code, text = await shok(app, "schedule:work", "--max-minutes=0")
    assert code == 0 and "Schedule worker started successfully." in text and ran == [1]
