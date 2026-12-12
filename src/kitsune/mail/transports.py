"""Mail transports: ``array`` (tests), ``log``, ``smtp`` and ``failover``."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any


class Transport:
    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        raise NotImplementedError


class ArrayTransport(Transport):
    """Keeps messages in memory (``mailer.transport.messages``)."""

    def __init__(self) -> None:
        self.messages: list[tuple[EmailMessage, list[str]]] = []

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        self.messages.append((mime, recipients))


class LogTransport(Transport):
    def __init__(self, app: Any, channel: str | None = None) -> None:
        self.app, self.channel = app, channel

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        self.app.make("log").channel(self.channel).info(f"Mail to {', '.join(recipients)}:\n{mime.as_string()}")


class SmtpTransport(Transport):
    def __init__(self, host: str = "127.0.0.1", port: int = 587, username: str | None = None, password: str | None = None,
                 encryption: str | None = "tls", timeout: float = 30, verify_peer: bool = True) -> None:
        self.host, self.port, self.username, self.password = host, port, username, password
        self.encryption, self.timeout, self.verify_peer = (encryption or "").lower() or None, timeout, verify_peer

    def _context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if not self.verify_peer:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _deliver(self, mime: EmailMessage, recipients: list[str]) -> None:
        if self.encryption == "ssl":
            client: smtplib.SMTP = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=self._context())
        else:
            client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        try:
            client.ehlo()
            if self.encryption == "tls":
                client.starttls(context=self._context())
                client.ehlo()
            if self.username:
                client.login(self.username, self.password or "")
            client.send_message(mime, to_addrs=recipients)
        finally:
            try:
                client.quit()
            except (smtplib.SMTPException, OSError):          # the message was already accepted: a rude hang-up at QUIT is not a failure
                client.close()

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        await asyncio.to_thread(self._deliver, mime, recipients)


class FailoverTransport(Transport):
    """Try each transport in order until one succeeds."""

    def __init__(self, transports: list[Transport]) -> None:
        self.transports = transports

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        last: Exception | None = None
        for t in self.transports:
            try:
                await t.send(mime, recipients)
                return
            except Exception as exc:
                last = exc
        raise last if last else RuntimeError("No mail transports configured.")


class RoundRobinTransport(Transport):
    """Spread messages over several transports, each in turn; if the chosen one fails the next is tried (Laravel's ``roundrobin``)."""

    def __init__(self, transports: list[Transport]) -> None:
        self.transports, self._next = transports, 0

    async def send(self, mime: EmailMessage, recipients: list[str]) -> None:
        if not self.transports:
            raise RuntimeError("No mail transports configured.")
        start, self._next = self._next, (self._next + 1) % len(self.transports)
        last: Exception | None = None
        for offset in range(len(self.transports)):
            try:
                await self.transports[(start + offset) % len(self.transports)].send(mime, recipients)
                return
            except Exception as exc:
                last = exc
        assert last is not None
        raise last
