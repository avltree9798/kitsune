"""Provider transports: exact request shapes (httpx MockTransport), SES against moto, sendmail via a real script, round-robin and failover."""
import base64
import json
import os
import stat
from email.message import EmailMessage

import httpx
import pytest

from kitsune.mail import Attachment, Content, Envelope, Mailable
from kitsune.mail.api_transports import MailgunTransport, MailTransportError, PostmarkTransport, ResendTransport, SendmailTransport, SesTransport, describe
from kitsune.mail.transports import ArrayTransport, RoundRobinTransport, Transport
from kitsune.support.aws import AwsClient


def message(bcc=False):
    mime = EmailMessage()
    mime["From"] = "Shop <shop@example.com>"
    mime["To"] = "Ann <ann@example.com>, bo@example.com"
    mime["Cc"] = "cc@example.com"
    mime["Reply-To"] = "help@example.com"
    mime["Subject"] = "Your order"
    mime.set_content("Plain body")
    mime.add_alternative("<p>HTML body</p>", subtype="html")
    mime.add_attachment(b"csv,data", maintype="text", subtype="csv", filename="order.csv")
    recipients = ["ann@example.com", "bo@example.com", "cc@example.com"] + (["hidden@example.com"] if bcc else [])
    return mime, recipients


def mocked(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_describe_extracts_addresses_bodies_attachments_and_hidden_recipients():
    mime, recipients = message(bcc=True)
    d = describe(mime, recipients)
    assert d["to"] == ["ann@example.com", "bo@example.com"] and d["cc"] == ["cc@example.com"] and d["bcc"] == ["hidden@example.com"]
    assert d["subject"] == "Your order" and d["text"].strip() == "Plain body" and d["html"].strip() == "<p>HTML body</p>" and d["reply_to"] == "help@example.com"
    assert d["attachments"][0]["name"] == "order.csv" and d["attachments"][0]["data"] == b"csv,data" and d["attachments"][0]["type"] == "text/csv"
    bare = EmailMessage()
    bare.set_content("only text")
    assert describe(bare, [])["html"] is None and describe(bare, [])["reply_to"] is None


async def test_postmark_request_shape_and_errors():
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), headers=dict(request.headers), body=json.loads(request.content))
        return httpx.Response(200, json={"ErrorCode": 0})

    mime, recipients = message(bcc=True)
    await PostmarkTransport("pm-token", "outbound", client=mocked(handler)).send(mime, recipients)
    assert seen["url"] == "https://api.postmarkapp.com/email" and seen["headers"]["x-postmark-server-token"] == "pm-token"
    body = seen["body"]
    assert body["From"] == "Shop <shop@example.com>" and body["To"] == "ann@example.com, bo@example.com" and body["Cc"] == "cc@example.com" and body["Bcc"] == "hidden@example.com"
    assert body["Subject"] == "Your order" and body["TextBody"].strip() == "Plain body" and body["HtmlBody"].strip() == "<p>HTML body</p>" and body["ReplyTo"] == "help@example.com"
    assert body["MessageStream"] == "outbound" and body["Attachments"][0]["Name"] == "order.csv" and base64.b64decode(body["Attachments"][0]["Content"]) == b"csv,data"
    only_bcc = EmailMessage()
    only_bcc["From"], only_bcc["Subject"] = "a@example.com", "s"
    only_bcc.set_content("x")
    await PostmarkTransport("t", client=mocked(handler)).send(only_bcc, ["secret@example.com"])
    assert seen["body"]["To"] == "secret@example.com" and "Bcc" not in seen["body"] and "MessageStream" not in seen["body"] and "Attachments" not in seen["body"]
    with pytest.raises(MailTransportError, match="Postmark rejected the message \\(422\\)"):
        await PostmarkTransport("t", client=mocked(lambda r: httpx.Response(422, text="bad"))).send(mime, recipients)


async def test_resend_request_shape():
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"], body=json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    mime, recipients = message(bcc=True)
    await ResendTransport("re_key", client=mocked(handler)).send(mime, recipients)
    body = seen["body"]
    assert seen["url"] == "https://api.resend.com/emails" and seen["auth"] == "Bearer re_key"
    assert body["to"] == ["ann@example.com", "bo@example.com"] and body["cc"] == ["cc@example.com"] and body["bcc"] == ["hidden@example.com"] and body["reply_to"] == "help@example.com"
    assert body["html"].strip() == "<p>HTML body</p>" and body["text"].strip() == "Plain body" and body["attachments"][0]["filename"] == "order.csv"
    lone = EmailMessage()
    lone["From"], lone["Subject"] = "a@example.com", "s"
    lone.set_content("x")
    await ResendTransport("k", client=mocked(handler)).send(lone, ["only@example.com"])
    assert seen["body"]["to"] == ["only@example.com"] and "bcc" not in seen["body"]
    with pytest.raises(MailTransportError):
        await ResendTransport("k", client=mocked(lambda r: httpx.Response(401, text="no"))).send(lone, ["x@example.com"])


async def test_mailgun_sends_the_mime_message_with_basic_auth():
    seen = {}

    async def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"], body=await request.aread())
        return httpx.Response(200, json={"id": "<1>"})

    mime, recipients = message()
    await MailgunTransport("mg.example.com", "key-1", "api.eu.mailgun.net", client=mocked(handler)).send(mime, recipients)
    assert seen["url"] == "https://api.eu.mailgun.net/v3/mg.example.com/messages.mime" and seen["auth"] == "Basic " + base64.b64encode(b"api:key-1").decode()
    assert seen["body"].count(b'name="to"') == 3 and b"Your order" in seen["body"] and b'name="message"' in seen["body"]
    with pytest.raises(MailTransportError, match="Mailgun"):
        await MailgunTransport("d", "k", client=mocked(lambda r: httpx.Response(500, text="x"))).send(mime, recipients)
    await MailgunTransport("d", "k", scheme="http", client=mocked(handler)).send(mime, recipients)
    assert seen["url"].startswith("http://api.mailgun.net/v3/d/")


async def test_ses_delivers_raw_mime_through_the_real_wire_format(aws):
    from moto.ses.models import ses_backends

    client = AwsClient(aws, "ses")
    await client.request("POST", f"{aws['endpoint']}/v2/email/identities", headers={"Content-Type": "application/json"}, body=json.dumps({"EmailIdentity": "shop@example.com"}).encode())
    mime, recipients = message(bcc=True)
    await SesTransport({**aws, "configuration_set": None, "options": {}}).send(mime, recipients)
    sent = [m for backend in ses_backends["123456789012"].values() for m in backend.sent_messages][-1]
    assert "Subject: Your order" in sent.raw_data and "order.csv" in sent.raw_data
    assert "hidden@example.com" in sent.destinations
    with pytest.raises(httpx.ConnectError):
        await SesTransport({**aws, "endpoint": "http://127.0.0.1:1"}).send(mime, recipients)


async def test_sendmail_pipes_the_message_to_the_binary(tmp_path):
    out = tmp_path / "captured.eml"
    args = tmp_path / "args.txt"
    script = tmp_path / "fake-sendmail"
    script.write_text(f'#!/bin/sh\necho "$@" > {args}\ncat > {out}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    mime, recipients = message()
    await SendmailTransport(f"{script} -i").send(mime, recipients)
    assert "Subject: Your order" in out.read_text() and args.read_text().strip() == "-i -- ann@example.com bo@example.com cc@example.com"
    failing = tmp_path / "failing-sendmail"
    failing.write_text("#!/bin/sh\necho 'no relay' >&2\nexit 75\n")
    failing.chmod(failing.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(MailTransportError, match="no relay"):
        await SendmailTransport(str(failing)).send(mime, recipients)
    slow = tmp_path / "slow-sendmail"
    slow.write_text("#!/bin/sh\nsleep 5\n")
    slow.chmod(slow.stat().st_mode | stat.S_IXUSR)
    import asyncio

    with pytest.raises(asyncio.TimeoutError):
        await SendmailTransport(str(slow), timeout=0.2).send(mime, recipients)


class Failing(Transport):
    def __init__(self):
        self.calls = 0

    async def send(self, mime, recipients):
        self.calls += 1
        raise RuntimeError("down")


async def test_round_robin_rotates_and_skips_failures():
    a, b = ArrayTransport(), ArrayTransport()
    robin = RoundRobinTransport([a, b])
    mime, recipients = message()
    for _ in range(4):
        await robin.send(mime, recipients)
    assert len(a.messages) == 2 and len(b.messages) == 2
    broken, good = Failing(), ArrayTransport()
    robin = RoundRobinTransport([broken, good])
    await robin.send(mime, recipients)
    await robin.send(mime, recipients)
    assert broken.calls == 1 and len(good.messages) == 2
    with pytest.raises(RuntimeError, match="down"):
        await RoundRobinTransport([Failing(), Failing()]).send(mime, recipients)
    with pytest.raises(RuntimeError, match="No mail transports"):
        await RoundRobinTransport([]).send(mime, recipients)


async def test_the_mail_manager_builds_every_provider_transport(app, aws):
    config = app.make("config")
    config.set("mail.mailers", {
        "ses": {"transport": "ses", **aws}, "mg": {"transport": "mailgun", "domain": "d", "secret": "s", "endpoint": "api.eu.mailgun.net"},
        "pm": {"transport": "postmark", "token": "t", "message_stream": "m"}, "rs": {"transport": "resend", "key": "k"}, "sm": {"transport": "sendmail", "path": "/bin/true -i"},
        "rr": {"transport": "roundrobin", "mailers": ["pm", "rs"]}, "nokey": {"transport": "resend"}})
    manager = app.make("mail")
    kinds = {n: type(manager.mailer(n).transport).__name__ for n in ("ses", "mg", "pm", "rs", "sm", "rr")}
    assert kinds == {"ses": "SesTransport", "mg": "MailgunTransport", "pm": "PostmarkTransport", "rs": "ResendTransport", "sm": "SendmailTransport", "rr": "RoundRobinTransport"}
    assert manager.mailer("mg").transport.endpoint == "api.eu.mailgun.net"
    with pytest.raises(ValueError, match="needs a 'secret'"):
        manager.mailer("nokey")


async def test_ses_configuration_sets_and_options_and_html_only_messages(aws):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.update(path=self.path, headers=dict(self.headers), body=self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        mime = EmailMessage()
        mime["From"], mime["To"], mime["Subject"] = "a@example.com", "b@example.com", "html only"
        mime.set_content("<p>only html</p>", subtype="html")
        await SesTransport({**aws, "endpoint": base, "configuration_set": "tracking", "options": {"EmailTags": [{"Name": "k", "Value": "v"}]}}).send(mime, ["b@example.com"])
        body = json.loads(received["body"])
        assert body["ConfigurationSetName"] == "tracking" and body["EmailTags"] == [{"Name": "k", "Value": "v"}] and received["path"] == "/v2/email/outbound-emails"
        assert received["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=test-key/") and "x-amz-date" in {k.lower() for k in received["headers"]}
        await PostmarkTransport("tok", endpoint=base).send(mime, ["b@example.com"])           # the default (non-injected) HTTP client, over a real socket
        assert received["path"] == "/email" and received["headers"]["X-Postmark-Server-Token"] == "tok"
        sent = json.loads(received["body"])
        assert "TextBody" not in sent and sent["HtmlBody"].strip() == "<p>only html</p>"
        await ResendTransport("rk", endpoint=base).send(mime, ["b@example.com"])
        sent = json.loads(received["body"])
        assert received["path"] == "/emails" and "text" not in sent and sent["html"].strip() == "<p>only html</p>"
    finally:
        server.shutdown()
