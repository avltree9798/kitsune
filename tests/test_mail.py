"""Mailables, transports (including real SMTP with STARTTLS/SSL/AUTH), queueing, failover, injection safety and the fake."""
import asyncio
import email
import secrets
from email import policy

import pytest

from kitsune.facades import Mail
from kitsune.mail import (
    ArrayTransport, Attachment, Content, Envelope, FailoverTransport, InvalidAddress, MailFake, Mailable, MessageSending, MessageSent,
    SendQueuedMailable, SmtpTransport,
)
from kitsune.mail.markdown import render_markdown_mail
from kitsune.mail.message import address, addresses
from kitsune.queue import Worker
from smtp_sink import SmtpSink
from app.models.user import User


class Welcome(Mailable):
    def __init__(self, name="Ann", note=""):
        self.name, self.note = name, note

    def envelope(self):
        return Envelope(subject="Welcome aboard", reply_to="support@example.com")

    def content(self):
        return Content(view="mail.welcome", text="mail.welcome_text")

    def attachments(self):
        return [Attachment.from_data(b"hello", "hello.txt", "text/plain")]


class Fluent(Mailable):
    def __init__(self, name):
        self.name, self.note = name, "n"

    def build(self):
        return self.subject("Fluent!").view("mail.welcome").text("mail.welcome_text").attach_data("a,b", "data.csv").from_(("Boss", "boss@example.com"))


class Invoice(Mailable):
    def __init__(self, number, name, url):
        self.number, self.name, self.url = number, name, url

    def build(self):
        return self.subject(f"Invoice {self.number}").markdown("mail.invoice")


def mime_of(assembled):
    return email.message_from_bytes(assembled.to_mime().as_bytes(), policy=policy.default)


@pytest.fixture
async def mail(app, client):
    app.make("config").set("mail.default", "array")
    return app.make("mail")


async def test_a_declarative_mailable_renders_html_text_attachments_and_headers(mail):
    sent = await mail.to("ann@example.com").send(Welcome("Ann", "Ok <b>"))
    msg = mime_of(sent)
    assert msg["Subject"] == "Welcome aboard" and msg["To"] == "ann@example.com" and msg["Reply-To"] == "support@example.com"
    assert msg["From"] == "Kitsune <hello@example.com>"
    assert "Rates & terms apply. Ok <b>" in msg.get_body(("plain",)).get_content()          # text part is NOT HTML-escaped
    assert "Rates &amp; terms apply. Ok &lt;b&gt;" in msg.get_body(("html",)).get_content()  # the HTML part is
    assert [p.get_filename() for p in msg.iter_attachments()] == ["hello.txt"]
    stored, recipients = mail.mailer().transport.messages[0]
    assert recipients == ["ann@example.com"]


async def test_fluent_mailables_text_fallback_and_cc_bcc_merge(mail):
    sent = await mail.to(["a@example.com", ("Bee", "b@example.com")]).cc("c@example.com").bcc("d@example.com").send(Fluent("Zed").to("e@example.com"))
    msg = mime_of(sent)
    assert msg["Subject"] == "Fluent!" and msg["From"] == "Boss <boss@example.com>" and "Bee <b@example.com>" in msg["To"] and msg["Cc"] == "c@example.com"
    assert "d@example.com" not in str(msg)                                                  # bcc never appears in headers...
    assert sorted(sent.recipients()) == ["a@example.com", "b@example.com", "c@example.com", "d@example.com", "e@example.com"]   # ...but is delivered to
    assert [p.get_filename() for p in msg.iter_attachments()] == ["data.csv"]
    html_only = Mailable()
    html_only.__dict__["_fluent"] = {"subject": "h", "view": None, "text": None, "html": "<p>Hi <b>there</b></p><style>x{}</style>", "markdown": None,
                                     "with": {}, "attachments": [], "from": None, "reply_to": None}
    assembled = html_only.assemble(None, {})
    assert assembled.text == "Hi there"                                                     # text derived from HTML, styles dropped


async def test_markdown_mail_is_escaped_and_links_are_filtered(mail):
    sent = await mail.to("x@example.com").send(Invoice("INV-9", "Ann <script>", "https://example.com/i/9"))
    html = mime_of(sent).get_body(("html",)).get_content()
    assert "<h1>Invoice INV-9</h1>" in html and "<strong>Ann &lt;script&gt;</strong>" in html and "<li>Item <em>two</em></li>" in html
    assert 'class="button" href="https://example.com/i/9"' in html
    assert "<script>" not in html and "javascript:" not in html                              # raw HTML is escaped, dangerous links dropped
    text = mime_of(sent).get_body(("plain",)).get_content()
    assert "View invoice: https://example.com/i/9" in text and "**" not in text
    page, plain = render_markdown_mail("[x](javascript:evil){button}\n\n1. para & more", "App <b>")
    assert "javascript" not in page and "App &lt;b&gt;" in page and "para &amp; more" in page


async def test_header_injection_and_bad_addresses_are_rejected(mail):
    class Evil(Mailable):
        def envelope(self):
            return Envelope(subject="Hi\r\nBcc: attacker@evil.com")

        def content(self):
            return Content(html="<p>x</p>")

    with pytest.raises(ValueError):
        await mail.to("a@example.com").send(Evil())
    for bad in ("not-an-email", "a@b", "a@b.com\r\nBcc: x@y.com", "a b@c.com", "", "<>", "a@@b.com"):
        with pytest.raises(InvalidAddress):
            address(bad)
    with pytest.raises(InvalidAddress):
        address(("Name\r\nInjected: 1", "a@b.com"))
    assert address(("Ann", "ann@example.com")) == "Ann <ann@example.com>" and address("Ann <ann@example.com>") == "Ann <ann@example.com>"
    assert addresses(None) == [] and addresses(User(name="U", email="u@example.com")) == ["u@example.com"] and addresses(["a@b.co", ("N", "c@d.co")]) == ["a@b.co", "N <c@d.co>"]


async def test_sending_without_recipients_or_content_fails_clearly(mail):
    with pytest.raises(ValueError, match="no recipients"):
        await mail.send(Welcome())
    with pytest.raises(ValueError, match="no content"):
        await mail.to("a@example.com").send(Mailable())


async def test_mail_events_and_raw_mail(app, mail):
    seen = []
    app.make("events").listen(MessageSending, lambda e: seen.append("sending"))
    app.make("events").listen(MessageSent, lambda e: seen.append("sent"))
    await mail.to("a@example.com").send(Welcome())
    assert seen == ["sending", "sent"]
    await mail.raw("just text", lambda m: m.to("r@example.com").subject("Raw").cc("c@example.com").bcc("b@example.com"))
    msg, recipients = mail.mailer().transport.messages[-1]
    assert msg["Subject"] == "Raw" and msg.get_content().strip() == "just text" and sorted(recipients) == ["b@example.com", "c@example.com", "r@example.com"]


async def test_queued_mail_is_sent_by_a_worker(app, mail):
    app.make("config").set("queue.default", "memory")
    await mail.to("q@example.com").queue(Welcome("Quinn"), queue="mails")
    await mail.to("l@example.com").later(0, Welcome("Later"))
    await Mail.queue(Welcome("Direct").to("d@example.com"))
    assert await app.make("queue").size("mails") == 1 and await app.make("queue").size() == 2
    await Worker(app).run(queues=["mails", "default"], stop_when_empty=True, sleep=0.01)
    names = [m.get_body(("plain",)).get_content().split(",")[0] for m, _ in mail.mailer().transport.messages]
    assert sorted(names) == ["Welcome", "Welcome", "Welcome"] and len(mail.mailer().transport.messages) == 3
    local = type("Local", (Mailable,), {})
    local.__qualname__ = "f.<locals>.Local"
    with pytest.raises(TypeError, match="inside a function"):
        SendQueuedMailable(local(), [], [], [], None)


async def test_a_tampered_queued_mail_payload_cannot_load_other_classes(app, mail):
    job = SendQueuedMailable(Welcome(), ["a@example.com"], [], [], None)
    job.path = "os:system"
    with pytest.raises(Exception):
        await job.handle()


async def test_failover_uses_the_next_transport(app, client):
    cfg = app.make("config")
    cfg.set("mail.mailers.broken", {"transport": "smtp", "host": "127.0.0.1", "port": 1, "encryption": None, "timeout": 1})
    cfg.set("mail.mailers.backup", {"transport": "array"})
    cfg.set("mail.mailers.chain", {"transport": "failover", "mailers": ["broken", "backup"]})
    cfg.set("mail.default", "chain")
    await app.make("mail").to("a@example.com").send(Welcome())
    assert len(app.make("mail").mailer("backup").transport.messages) == 1
    cfg.set("mail.mailers.alldown", {"transport": "failover", "mailers": ["broken"]})
    with pytest.raises(OSError):
        await app.make("mail").mailer("alldown").send_now(Welcome(), "a@example.com")
    with pytest.raises(RuntimeError, match="No mail transports"):
        await FailoverTransport([]).send(None, [])


async def test_log_transport_writes_the_message(app, client, tmp_path):
    cfg = app.make("config")
    cfg.set("logging", {"default": "single", "channels": {"single": {"driver": "single", "path": str(tmp_path / "mail.log")}}})
    app.forget_instance("log")
    cfg.set("mail.default", "log")
    await app.make("mail").to("log@example.com").send(Welcome())
    app.make("log").close()
    text = (tmp_path / "mail.log").read_text()
    assert "Mail to log@example.com" in text and "Subject: Welcome aboard" in text


def test_unknown_mailers_and_transports(app):
    with pytest.raises(KeyError):
        app.make("mail").mailer("nope")
    app.make("config").set("mail.mailers.weird", {"transport": "pigeon"})
    with pytest.raises(ValueError, match="Unsupported mail transport"):
        app.make("mail").mailer("weird")


# ---- real SMTP ----------------------------------------------------------------------------------------------------------------------
async def test_smtp_plain_with_auth_delivers_the_message(app, client):
    sink = await SmtpSink(username="user", password="s3cret").start()
    try:
        cfg = app.make("config")
        cfg.set("mail.mailers.smtp", {"transport": "smtp", "host": "127.0.0.1", "port": sink.port, "username": "user", "password": "s3cret", "encryption": None})
        await app.make("mail").mailer("smtp").send_now(Welcome("Smtp"), "to@example.com", "cc@example.com", "bcc@example.com")
        got = sink.messages[0]
        assert got["from"] == "hello@example.com" and sorted(got["to"]) == ["bcc@example.com", "cc@example.com", "to@example.com"]
        assert "Subject: Welcome aboard" in got["data"] and "Welcome, Smtp!" in got["data"]
        assert "bcc@example.com" not in got["data"].split("\r\n\r\n")[0]                    # not in the headers

        cfg.set("mail.mailers.smtp.password", "wrong")
        app.forget_instance("mail")
        with pytest.raises(Exception, match="535|credentials"):
            await app.make("mail").mailer("smtp").send_now(Welcome(), "to@example.com")
    finally:
        await sink.stop()


async def test_smtp_starttls_and_implicit_ssl(app, client):
    for mode, kwargs in (("tls", {"tls": True}), ("ssl", {"implicit_tls": True})):
        sink = await SmtpSink(username="u", password="p", **kwargs).start()
        try:
            transport = SmtpTransport("127.0.0.1", sink.port, "u", "p", mode, 5, verify_peer=False)
            m = Welcome("Secure").assemble(app.make("view"), {"from": "from@example.com"})
            m.to = ["t@example.com"]
            await transport.send(m.to_mime(), m.recipients())
            assert sink.messages[0]["secure"] is True and "STARTTLS" in sink.commands or mode == "ssl"
        finally:
            await sink.stop()
    strict = SmtpTransport("127.0.0.1", 1, encryption="tls", verify_peer=True)
    assert strict._context().verify_mode.name == "CERT_REQUIRED"


# ---- the fake -----------------------------------------------------------------------------------------------------------------------------
async def test_mail_fake_records_and_asserts(app, client):
    fake = Mail.fake()
    assert isinstance(fake, MailFake) and fake.mailer() is fake
    await Mail.to("a@example.com").send(Welcome("A"))
    await Mail.send(Welcome("B").to("b@example.com"))
    await Mail.to("c@example.com").queue(Fluent("C"))
    await Mail.queue(Welcome("D").to("d@example.com"))
    fake.assert_sent(Welcome, times=2)
    fake.assert_sent(Welcome, lambda m: m.name == "A")
    fake.assert_sent_to(Welcome, "a@example.com")
    fake.assert_not_sent(Fluent)
    fake.assert_queued(Fluent)
    fake.assert_queued(Welcome, lambda m: m.name == "D")
    for failing in (lambda: fake.assert_sent(Fluent), lambda: fake.assert_sent(Welcome, times=9), lambda: fake.assert_sent_to(Welcome, "z@example.com"),
                    lambda: fake.assert_not_sent(Welcome), lambda: fake.assert_queued(Invoice), lambda: fake.assert_nothing_sent()):
        with pytest.raises(AssertionError):
            failing()
    assert fake.to("x@example.com") is not None and fake.mailer("anything") is fake
