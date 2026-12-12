"""``MailMessage``: the fluent builder notifications use for their mail channel."""

from __future__ import annotations

from typing import Any


class MailMessage:
    def __init__(self) -> None:
        self._subject: str | None = None
        self._greeting: str | None = None
        self._salutation: str | None = None
        self._level = "info"
        self._parts: list[tuple[str, Any]] = []
        self._from: Any = None
        self._cc: list[Any] = []
        self._bcc: list[Any] = []
        self._reply_to: Any = None
        self._attachments: list[Any] = []

    def subject(self, subject: str) -> "MailMessage":
        self._subject = subject
        return self

    def greeting(self, text: str) -> "MailMessage":
        self._greeting = text
        return self

    def salutation(self, text: str) -> "MailMessage":
        self._salutation = text
        return self

    def line(self, text: str) -> "MailMessage":
        self._parts.append(("line", text))
        return self

    def action(self, text: str, url: str) -> "MailMessage":
        self._parts.append(("action", (text, url)))
        return self

    def level(self, level: str) -> "MailMessage":
        self._level = level
        return self

    def error(self) -> "MailMessage":
        return self.level("error")

    def success(self) -> "MailMessage":
        return self.level("success")

    def from_(self, addr: Any) -> "MailMessage":
        self._from = addr
        return self

    def cc(self, *addrs: Any) -> "MailMessage":
        self._cc.extend(addrs)
        return self

    def bcc(self, *addrs: Any) -> "MailMessage":
        self._bcc.extend(addrs)
        return self

    def reply_to(self, addr: Any) -> "MailMessage":
        self._reply_to = addr
        return self

    def attach_data(self, data: bytes | str, name: str, mime: str | None = None) -> "MailMessage":
        self._attachments.append((data, name, mime))
        return self

    def to_markdown(self, app_name: str) -> str:
        parts = [f"# {self._greeting or ('Whoops!' if self._level == 'error' else 'Hello!')}"]
        for kind, value in self._parts:
            parts.append(f"[{value[0]}]({value[1]}){{button}}" if kind == "action" else value)
        parts.append(self._salutation or f"Regards,\n{app_name}")
        return "\n\n".join(parts)

    def to_mailable(self, app_name: str) -> Any:
        from kitsune.mail.markdown import render_markdown_mail
        from kitsune.mail.message import Content, Mailable

        source = self.to_markdown(app_name)
        html, text = render_markdown_mail(source, app_name)
        message = self

        class _Built(Mailable):
            def envelope(self_inner) -> Any:
                from kitsune.mail.message import Envelope

                return Envelope(subject=message._subject or "Notification", from_=message._from, reply_to=message._reply_to,
                                cc=message._cc or None, bcc=message._bcc or None)

            def content(self_inner) -> Content:
                return Content(html=html, plain=text)

            def attachments(self_inner) -> list[Any]:
                from kitsune.mail.message import Attachment

                return [Attachment.from_data(d, n, m) for d, n, m in message._attachments]

        return _Built()
