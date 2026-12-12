"""Transports that deliver through a provider's HTTP API (SES, Mailgun, Postmark, Resend) or a local ``sendmail`` binary."""

from __future__ import annotations

import asyncio
import base64
import json
import shlex
from email.message import EmailMessage
from email.utils import getaddresses
from typing import Any

import httpx

from kitsune.mail.transports import Transport
from kitsune.support.aws import AwsClient


class MailTransportError(Exception):
    """The provider (or ``sendmail``) refused the message."""

    def __init__(self, provider: str, status: int, body: str) -> None:
        super().__init__(f"{provider} rejected the message ({status}): {body[:300]}")
        self.provider, self.status, self.body = provider, status, body


def _addresses(mime: EmailMessage, header: str) -> list[str]:
    return [a for _, a in getaddresses(mime.get_all(header, []))]


def describe(mime: EmailMessage, recipients: list[str]) -> dict[str, Any]:
    """The pieces JSON-based providers need: addresses, subject, bodies and attachments."""
    text = mime.get_body(preferencelist=("plain",))
    html = mime.get_body(preferencelist=("html",))
    attachments = []
    for part in mime.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        attachments.append({"name": part.get_filename() or "attachment", "data": payload, "type": part.get_content_type(), "cid": (part.get("Content-ID") or "").strip("<>") or None})
    shown = {a.lower() for h in ("To", "Cc") for a in _addresses(mime, h)}
    return {"from": str(mime.get("From", "")), "to": _addresses(mime, "To"), "cc": _addresses(mime, "Cc"),
            "bcc": [r for r in recipients if r.lower() not in shown], "reply_to": str(mime.get("Reply-To", "")) or None, "subject": str(mime.get("Subject", "")),
            "text": text.get_content() if text is not None else None, "html": html.get_content() if html is not None else None, "attachments": attachments}


class _HttpTransport(Transport):
    provider = "mail provider"

    def __init__(self, client: httpx.AsyncClient | None = None, timeout: float = 30) -> None:
        self._client, self.timeout = client, timeout

    async def _post(self, url: str, **kwargs: Any) -> httpx.Response:
        if self._client is not None:
            response = await self._client.post(url, **kwargs)
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(url, **kwargs)
        if response.status_code >= 300:
            raise MailTransportError(self.provider, response.status_code, response.text)
        return response


class SesTransport(Transport):
    """Amazon SES (v2 API), sending the raw MIME message so attachments, inline images and custom headers survive unchanged."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.aws = AwsClient(config, "ses")
        self.configuration_set = config.get("configuration_set")
        self.options = config.get("options", {})

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        body: dict[str, Any] = {"Content": {"Raw": {"Data": base64.b64encode(mime.as_bytes()).decode()}}, "Destination": {"ToAddresses": recipients}}
        if self.configuration_set:
            body["ConfigurationSetName"] = self.configuration_set
        body.update(self.options)
        url = f"{self.aws.host_url(f'email.{self.aws.region}.amazonaws.com')}/v2/email/outbound-emails"
        await self.aws.request("POST", url, headers={"Content-Type": "application/json"}, body=json.dumps(body).encode())


class MailgunTransport(_HttpTransport):
    provider = "Mailgun"

    def __init__(self, domain: str, secret: str, endpoint: str = "api.mailgun.net", scheme: str = "https", client: httpx.AsyncClient | None = None) -> None:
        super().__init__(client)
        self.domain, self.secret, self.endpoint, self.scheme = domain, secret, endpoint, scheme

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        await self._post(f"{self.scheme}://{self.endpoint}/v3/{self.domain}/messages.mime", auth=("api", self.secret),
                         data={"to": recipients}, files={"message": ("message.mime", mime.as_bytes(), "message/rfc822")})


class PostmarkTransport(_HttpTransport):
    provider = "Postmark"

    def __init__(self, token: str, message_stream: str | None = None, endpoint: str = "https://api.postmarkapp.com", client: httpx.AsyncClient | None = None) -> None:
        super().__init__(client)
        self.token, self.message_stream, self.endpoint = token, message_stream, endpoint.rstrip("/")

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        d = describe(mime, recipients)
        payload: dict[str, Any] = {"From": d["from"], "To": ", ".join(d["to"] or d["bcc"]), "Subject": d["subject"]}
        if d["to"] and d["bcc"]:
            payload["Bcc"] = ", ".join(d["bcc"])
        if d["cc"]:
            payload["Cc"] = ", ".join(d["cc"])
        if d["reply_to"]:
            payload["ReplyTo"] = d["reply_to"]
        if d["text"] is not None:
            payload["TextBody"] = d["text"]
        if d["html"] is not None:
            payload["HtmlBody"] = d["html"]
        if self.message_stream:
            payload["MessageStream"] = self.message_stream
        if d["attachments"]:
            payload["Attachments"] = [{"Name": a["name"], "Content": base64.b64encode(a["data"]).decode(), "ContentType": a["type"],
                                       **({"ContentID": f"cid:{a['cid']}"} if a["cid"] else {})} for a in d["attachments"]]
        await self._post(f"{self.endpoint}/email", json=payload, headers={"X-Postmark-Server-Token": self.token, "Accept": "application/json"})


class ResendTransport(_HttpTransport):
    provider = "Resend"

    def __init__(self, key: str, endpoint: str = "https://api.resend.com", client: httpx.AsyncClient | None = None) -> None:
        super().__init__(client)
        self.key, self.endpoint = key, endpoint.rstrip("/")

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        d = describe(mime, recipients)
        payload: dict[str, Any] = {"from": d["from"], "to": d["to"] or d["bcc"], "subject": d["subject"]}
        if d["to"] and d["bcc"]:
            payload["bcc"] = d["bcc"]
        if d["cc"]:
            payload["cc"] = d["cc"]
        if d["reply_to"]:
            payload["reply_to"] = d["reply_to"]
        if d["text"] is not None:
            payload["text"] = d["text"]
        if d["html"] is not None:
            payload["html"] = d["html"]
        if d["attachments"]:
            payload["attachments"] = [{"filename": a["name"], "content": base64.b64encode(a["data"]).decode()} for a in d["attachments"]]
        await self._post(f"{self.endpoint}/emails", json=payload, headers={"Authorization": f"Bearer {self.key}"})


class SendmailTransport(Transport):
    """Pipe the message to a local ``sendmail``-compatible binary (Postfix, Exim, msmtp). Recipients are passed after ``--``, never interpolated into a shell."""

    def __init__(self, path: str = "/usr/sbin/sendmail -i", timeout: float = 30) -> None:
        self.command, self.timeout = shlex.split(path), timeout

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        process = await asyncio.create_subprocess_exec(*self.command, "--", *recipients, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            _, stderr = await asyncio.wait_for(process.communicate(mime.as_bytes()), self.timeout)
        except asyncio.TimeoutError:
            process.kill()
            raise
        if process.returncode:
            raise MailTransportError("sendmail", process.returncode, stderr.decode(errors="replace"))
