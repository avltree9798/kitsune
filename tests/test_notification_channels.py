"""Slack, Vonage, Twilio and signed webhook channels: exact request shapes and failure handling."""
import hashlib
import hmac
import json

import httpx
import pytest

from kitsune.notifications import AnonymousNotifiable, Notification
from kitsune.notifications.http_channels import (ChannelError, SlackChannel, SlackMessage, SmsMessage, TwilioChannel, VonageChannel, WebhookChannel, WebhookMessage,
                                                 sign_webhook)
from app.models.user import User


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class Deployed(Notification):
    def via(self, notifiable):
        return ["slack", "vonage", "twilio", "webhook"]

    def to_slack(self, notifiable):
        return SlackMessage("Deployed *v1*").from_("Deployer", ":rocket:").to("#ops").unfurl_links(False)

    def to_vonage(self, notifiable):
        return SmsMessage("Deployed v1").from_("Kitsune")

    def to_twilio(self, notifiable):
        return "Deployed v1"

    def to_webhook(self, notifiable):
        return WebhookMessage({"event": "deployed", "version": 1}).header("X-Source", "ci").secret("whsec")


def anon(**routes):
    target = AnonymousNotifiable()
    for channel, route in routes.items():
        target.route(channel, route)
    return target


def test_slack_blocks_build_the_documented_payload():
    message = (SlackMessage().text("Fallback").from_("Bot", ":tada:").icon_url("https://x/i.png").to("#general").unfurl_links().thread("123.4")
               .header_block("Release").section_block("*Notes*", ["*Version*\n1.0", "*Env*\nprod"], {"type": "image", "image_url": "https://x/a.png", "alt_text": "a"})
               .divider_block().context_block("by Ann", "2 min ago").image_block("https://x/p.png", "plot", "Plot").image_block("https://x/q.png")
               .actions_block(("Open", "https://example.com")).attachment(color="#36a64f", text="legacy"))
    payload = message.to_payload()
    assert payload["text"] == "Fallback" and payload["username"] == "Bot" and payload["icon_emoji"] == ":tada:" and payload["icon_url"] == "https://x/i.png"
    assert payload["channel"] == "#general" and payload["unfurl_links"] is True and payload["thread_ts"] == "123.4" and payload["attachments"] == [{"color": "#36a64f", "text": "legacy"}]
    kinds = [b["type"] for b in payload["blocks"]]
    assert kinds == ["header", "section", "divider", "context", "image", "image", "actions"]
    assert payload["blocks"][0]["text"] == {"type": "plain_text", "text": "Release", "emoji": True} and payload["blocks"][1]["fields"][0] == {"type": "mrkdwn", "text": "*Version*\n1.0"}
    assert payload["blocks"][4]["title"]["text"] == "Plot" and "title" not in payload["blocks"][5] and payload["blocks"][6]["elements"][0]["url"] == "https://example.com"
    assert SmsMessage().content("body")._content == "body" and SlackMessage().section_block("only text").to_payload()["blocks"] == [{"type": "section", "text": {"type": "mrkdwn", "text": "only text"}}]
    assert SlackMessage("plain").to_payload() == {"text": "plain"} and SlackMessage().content("c").to_payload() == {"text": "c"}
    assert SlackMessage().section_block(fields=["a"]).to_payload()["blocks"][0] == {"type": "section", "fields": [{"type": "mrkdwn", "text": "a"}]}


async def test_slack_incoming_webhook_and_bot_token_modes(app):
    seen = []

    def handler(request):
        seen.append((str(request.url), dict(request.headers), json.loads(request.content)))
        return httpx.Response(200, text="ok") if "hooks" in str(request.url) else httpx.Response(200, json={"ok": True, "ts": "1.2"})

    channel = SlackChannel(app, client_for(handler))
    await channel.send(anon(slack="https://hooks.slack.com/services/T/B/X"), Deployed())
    assert seen[0][0] == "https://hooks.slack.com/services/T/B/X" and seen[0][2]["text"] == "Deployed *v1*" and seen[0][2]["channel"] == "#ops"
    app.make("config").set("services.slack.notifications.bot_user_oauth_token", "xoxb-1")
    body = await channel.send(anon(slack="C123"), Deployed())
    assert seen[1][0] == "https://slack.com/api/chat.postMessage" and seen[1][1]["authorization"] == "Bearer xoxb-1" and body["ts"] == "1.2"
    class Plain(Notification):
        def to_slack(self, notifiable):
            return "just text"

    await channel.send(anon(slack="C999"), Plain())
    assert seen[2][2] == {"text": "just text", "channel": "C999"}
    assert await channel.send(anon(), Deployed()) is None


async def test_slack_failures(app):
    bad_hook = SlackChannel(app, client_for(lambda r: httpx.Response(404, text="no_service")))
    with pytest.raises(ChannelError, match="Slack: 404 no_service"):
        await bad_hook.send(anon(slack="https://hooks.slack.com/x"), Deployed())
    with pytest.raises(ChannelError, match="bot_user_oauth_token is not configured"):
        await SlackChannel(app, client_for(lambda r: httpx.Response(200))).send(anon(slack="C1"), Deployed())
    app.make("config").set("services.slack.notifications.bot_user_oauth_token", "t")
    with pytest.raises(ChannelError, match="channel_not_found"):
        await SlackChannel(app, client_for(lambda r: httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))).send(anon(slack="C1"), Deployed())
    with pytest.raises(ChannelError, match="HTTP 502"):
        await SlackChannel(app, client_for(lambda r: httpx.Response(502))).send(anon(slack="C1"), Deployed())


async def test_vonage_sms(app):
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), body=dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(200, json={"messages": [{"status": "0"}]})

    app.make("config").set("services.vonage", {"key": "vk", "secret": "vs", "sms_from": "Default"})
    await VonageChannel(app, client_for(handler)).send(anon(vonage="+447700900123"), Deployed())
    assert seen["url"] == "https://rest.nexmo.com/sms/json" and seen["body"] == {"api_key": "vk", "api_secret": "vs", "from": "Kitsune", "to": "447700900123", "text": "Deployed v1", "type": "unicode"}

    class TextOnly(Notification):
        def to_vonage(self, notifiable):
            return "string message"

    await VonageChannel(app, client_for(handler)).send(anon(vonage="1"), TextOnly())
    assert seen["body"]["from"] == "Default"
    assert await VonageChannel(app, client_for(handler)).send(anon(), Deployed()) is None
    with pytest.raises(ChannelError, match="Vonage: Invalid Credentials"):
        await VonageChannel(app, client_for(lambda r: httpx.Response(200, json={"messages": [{"status": "4", "error-text": "Invalid Credentials"}]}))).send(anon(vonage="1"), Deployed())
    with pytest.raises(ChannelError, match="HTTP 500"):
        await VonageChannel(app, client_for(lambda r: httpx.Response(500))).send(anon(vonage="1"), Deployed())
    app.make("config").set("services.vonage.sms_from", None)
    with pytest.raises(ChannelError, match="no sender"):
        await VonageChannel(app, client_for(handler)).send(anon(vonage="1"), TextOnly())


async def test_twilio_sms(app):
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"], body=dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(201, json={"sid": "SM1"})

    app.make("config").set("services.twilio", {"sid": "AC1", "token": "tok", "from": "+15550001"})
    body = await TwilioChannel(app, client_for(handler)).send(anon(twilio="+15551112"), Deployed())
    import base64

    assert seen["url"] == "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages.json" and seen["auth"] == "Basic " + base64.b64encode(b"AC1:tok").decode()
    assert seen["body"] == {"To": "+15551112", "From": "+15550001", "Body": "Deployed v1"} and body["sid"] == "SM1"
    assert await TwilioChannel(app, client_for(handler)).send(anon(), Deployed()) is None
    with pytest.raises(ChannelError, match="Twilio: bad number"):
        await TwilioChannel(app, client_for(lambda r: httpx.Response(400, json={"message": "bad number"}))).send(anon(twilio="x"), Deployed())
    with pytest.raises(ChannelError, match="HTTP 500"):
        await TwilioChannel(app, client_for(lambda r: httpx.Response(500))).send(anon(twilio="x"), Deployed())
    app.make("config").set("services.twilio.from", None)

    class Sender(Notification):
        def to_twilio(self, notifiable):
            return SmsMessage("x").from_("+1999")

    await TwilioChannel(app, client_for(handler)).send(anon(twilio="+1"), Sender())
    assert seen["body"]["From"] == "+1999"
    with pytest.raises(ChannelError, match="no sender"):
        await TwilioChannel(app, client_for(handler)).send(anon(twilio="+1"), Deployed())


async def test_signed_webhooks(app):
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), headers=dict(request.headers), body=request.content)
        return httpx.Response(204)

    await WebhookChannel(app, client_for(handler)).send(anon(webhook="https://hooks.example.com/in"), Deployed())
    headers, body = seen["headers"], seen["body"]
    assert json.loads(body) == {"event": "deployed", "version": 1} and headers["x-source"] == "ci" and headers["content-type"] == "application/json"
    expected = hmac.new(b"whsec", headers["x-kitsune-timestamp"].encode() + b"." + body, hashlib.sha256).hexdigest()
    assert headers["x-kitsune-signature"] == "sha256=" + expected and sign_webhook("whsec", headers["x-kitsune-timestamp"], body) == expected

    class Unsigned(Notification):
        def to_webhook(self, notifiable):
            return {"plain": True}

    await WebhookChannel(app, client_for(handler)).send(anon(webhook="http://localhost:9/x"), Unsigned())
    assert "x-kitsune-signature" not in seen["headers"]

    class Own(Notification):
        def to_webhook(self, notifiable):
            return WebhookMessage().data([1]).url("https://own.example.com/").secret("s")

    await WebhookChannel(app, client_for(handler)).send(anon(), Own())
    assert seen["url"] == "https://own.example.com/"
    assert await WebhookChannel(app, client_for(handler)).send(anon(), Unsigned()) is None
    with pytest.raises(ChannelError, match="must be http"):
        await WebhookChannel(app, client_for(handler)).send(anon(webhook="file:///etc/passwd"), Unsigned())
    with pytest.raises(ChannelError, match="HTTP 500"):
        await WebhookChannel(app, client_for(lambda r: httpx.Response(500))).send(anon(webhook="https://x/"), Unsigned())


async def test_real_sockets_with_the_default_http_client(app):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    got = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            got["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        await WebhookChannel(app).send(anon(webhook=f"http://127.0.0.1:{server.server_port}/"), Deployed())
        assert json.loads(got["body"]) == {"event": "deployed", "version": 1}
    finally:
        server.shutdown()


async def test_the_manager_dispatches_to_the_built_in_http_channels_and_models_route_phone_numbers(app, client):
    from kitsune.notifications import Notifiable

    class Phoned(Notifiable):
        phone_number = "+4400"

    user = Phoned()
    assert user.route_notification_for("vonage") == "+4400" and user.route_notification_for("twilio") == "+4400" and user.route_notification_for("slack") is None
    sender = app.make("notifications")
    for name in ("slack", "vonage", "twilio", "webhook"):
        assert type(sender._driver(name)).__name__ == name.capitalize() + "Channel"
    with pytest.raises(ValueError, match="is not defined"):
        sender._driver("carrier-pigeon")
