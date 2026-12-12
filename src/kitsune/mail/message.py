"""Mailables and the MIME message they build."""

from __future__ import annotations

import html
import mimetypes
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import Any

_ADDRESS = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


class InvalidAddress(ValueError):
    pass


def address(value: Any) -> str:
    """Normalise ``"a@b.co"``, ``("Name", "a@b.co")`` or ``"Name <a@b.co>"`` to an RFC 5322 mailbox, rejecting anything dubious."""
    if isinstance(value, (tuple, list)):
        name, email = (value[0], value[1]) if len(value) == 2 else ("", value[0])
    else:
        name, email = parseaddr(str(value))
    # control characters anywhere in the input are an attack (header injection), not a typo: reject, don't "clean up"
    if re.search(r"[\r\n\x00]", f"{value}") or re.search(r"[\r\n\x00]", f"{name}{email}") or not _ADDRESS.match(email or ""):
        raise InvalidAddress(f"Invalid email address: {value!r}")
    return formataddr((name, email)) if name else email


def addresses(values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, tuple)) or hasattr(values, "email"):
        values = [values]
    return [address(getattr(v, "email", v)) for v in values]


@dataclass
class Attachment:
    name: str
    data: bytes
    mime: str = "application/octet-stream"

    @classmethod
    def from_path(cls, path: str, name: str | None = None, mime: str | None = None) -> "Attachment":
        import os

        with open(path, "rb") as fh:
            data = fh.read()
        filename = name or os.path.basename(path)
        return cls(filename, data, mime or mimetypes.guess_type(filename)[0] or "application/octet-stream")

    @classmethod
    def from_data(cls, data: bytes | str, name: str, mime: str | None = None) -> "Attachment":
        return cls(name, data.encode() if isinstance(data, str) else data, mime or mimetypes.guess_type(name)[0] or "application/octet-stream")


@dataclass
class Envelope:
    subject: str = ""
    from_: Any = None
    reply_to: Any = None
    to: Any = None
    cc: Any = None
    bcc: Any = None


@dataclass
class Content:
    view: str | None = None          # an HTML view
    text: str | None = None          # a plain-text view
    html: str | None = None          # literal HTML
    plain: str | None = None         # literal plain text (``text`` is the *name* of a text view)
    markdown: str | None = None      # a view containing Markdown
    with_: dict[str, Any] = field(default_factory=dict)


class Mailable:
    """Subclass and describe the message either declaratively (``envelope``/``content``/``attachments``) or fluently in ``build()``."""

    def __init_subclass__(cls, **kw: Any) -> None:
        super().__init_subclass__(**kw)

    def _state(self) -> dict[str, Any]:
        return self.__dict__.setdefault("_fluent", {"subject": None, "view": None, "text": None, "html": None, "markdown": None,
                                                    "with": {}, "attachments": [], "from": None, "reply_to": None})

    # -- declarative API (override) -------------------------------------------------------------------------------
    def envelope(self) -> Envelope:
        return Envelope()

    def content(self) -> Content:
        return Content()

    def attachments(self) -> list[Attachment]:
        return []

    def build(self) -> "Mailable":
        return self

    # -- fluent API ---------------------------------------------------------------------------------------------------
    def subject(self, subject: str) -> "Mailable":
        self._state()["subject"] = subject
        return self

    def view(self, name: str, data: dict[str, Any] | None = None) -> "Mailable":
        self._state()["view"] = name
        self._state()["with"].update(data or {})
        return self

    def text(self, name: str) -> "Mailable":
        self._state()["text"] = name
        return self

    def markdown(self, name: str, data: dict[str, Any] | None = None) -> "Mailable":
        self._state()["markdown"] = name
        self._state()["with"].update(data or {})
        return self

    def with_(self, data: dict[str, Any]) -> "Mailable":
        self._state()["with"].update(data)
        return self

    def attach(self, path: str, name: str | None = None, mime: str | None = None) -> "Mailable":
        self._state()["attachments"].append(Attachment.from_path(path, name, mime))
        return self

    def attach_data(self, data: bytes | str, name: str, mime: str | None = None) -> "Mailable":
        self._state()["attachments"].append(Attachment.from_data(data, name, mime))
        return self

    def from_(self, addr: Any) -> "Mailable":
        self._state()["from"] = addr
        return self

    def reply_to(self, addr: Any) -> "Mailable":
        self._state()["reply_to"] = addr
        return self

    # -- recipients may also be set on the mailable itself ----------------------------------------------------------------
    def to(self, *recipients: Any) -> "Mailable":
        self.__dict__.setdefault("_to", []).extend(r for item in recipients for r in (item if isinstance(item, list) else [item]))
        return self

    def cc(self, *recipients: Any) -> "Mailable":
        self.__dict__.setdefault("_cc", []).extend(recipients)
        return self

    def bcc(self, *recipients: Any) -> "Mailable":
        self.__dict__.setdefault("_bcc", []).extend(recipients)
        return self

    # -- assembly --------------------------------------------------------------------------------------------------------------
    def assemble(self, views: Any, defaults: dict[str, Any]) -> "Assembled":
        built = self.build()
        st = built._state()
        env, content = built.envelope(), built.content()
        data = {**{k: v for k, v in vars(built).items() if not k.startswith("_")}, **content.with_, **st["with"]}
        view, text, raw_html, md = st["view"] or content.view, st["text"] or content.text, content.html or st["html"], st["markdown"] or content.markdown
        html_body = text_body = None
        if md:
            from kitsune.mail.markdown import render_markdown_mail

            source = views.make(md, data).render()
            html_body, text_body = render_markdown_mail(source, defaults.get("name", ""))
        if view:
            html_body = views.make(view, data).render()
        if raw_html:
            html_body = raw_html
        if text:
            text_body = views.make(text, data).render()
        if content.plain:
            text_body = content.plain
        if html_body is None and text_body is None:
            raise ValueError(f"{type(self).__name__} has no content: set a view, text, html or markdown.")
        if text_body is None and html_body is not None:
            text_body = re.sub(r"\s+\n", "\n", html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"(?is)<(style|script).*?</\1>", "", html_body)))).strip()
        return Assembled(
            subject=st["subject"] or env.subject or type(self).__name__,
            from_=st["from"] or env.from_ or defaults.get("from"), reply_to=st["reply_to"] or env.reply_to,
            to=[*addresses(env.to), *addresses(self.__dict__.get("_to"))], cc=[*addresses(env.cc), *addresses(self.__dict__.get("_cc"))],
            bcc=[*addresses(env.bcc), *addresses(self.__dict__.get("_bcc"))], html=html_body, text=text_body,
            attachments=[*built.attachments(), *st["attachments"]],
        )


@dataclass
class Assembled:
    subject: str
    from_: Any
    reply_to: Any
    to: list[str]
    cc: list[str]
    bcc: list[str]
    html: str | None
    text: str | None
    attachments: list[Attachment]

    def recipients(self) -> list[str]:
        return [parseaddr(a)[1] for a in [*self.to, *self.cc, *self.bcc]]

    def to_mime(self) -> EmailMessage:
        """Build the MIME message. ``EmailMessage`` refuses CR/LF in headers, which is what stops header injection."""
        msg = EmailMessage()
        msg["Subject"] = self.subject
        if self.from_:
            msg["From"] = address(self.from_)
        if self.reply_to:
            msg["Reply-To"] = address(self.reply_to)
        if self.to:
            msg["To"] = ", ".join(self.to)
        if self.cc:
            msg["Cc"] = ", ".join(self.cc)
        msg.set_content(self.text or "")
        if self.html:
            msg.add_alternative(self.html, subtype="html")
        for a in self.attachments:
            maintype, _, subtype = a.mime.partition("/")
            msg.add_attachment(a.data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=a.name)
        return msg
