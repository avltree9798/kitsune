"""``Mail``: send, queue and fake mailables."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from kitsune.mail.message import Assembled, Mailable, addresses
from kitsune.mail.transports import ArrayTransport, FailoverTransport, LogTransport, RoundRobinTransport, SmtpTransport, Transport
from kitsune.queue.job import Job, JobSerialisationError, _decode, _encode, PendingDispatch
from kitsune.support.helpers import import_string


class _MessageEvent:
    def __init__(self, mailable: Any, message: Assembled) -> None:
        self.mailable, self.message = mailable, message


class MessageSending(_MessageEvent):
    pass


class MessageSent(_MessageEvent):
    pass


def _app() -> Any:
    from kitsune.foundation.application import Application

    return Application.get_instance()


class SendQueuedMailable(Job):
    """Queued form of ``Mail.queue(mailable)``: the mailable travels as (class, JSON data)."""

    tries = 3
    backoff = [10, 60]

    def __init__(self, mailable: Mailable, to: list[str], cc: list[str], bcc: list[str], mailer: str | None) -> None:
        cls = type(mailable)
        if "<locals>" in cls.__qualname__:
            raise JobSerialisationError(f"Mailable {cls.__qualname__} is defined inside a function and cannot be queued.")
        self.path = f"{cls.__module__}:{cls.__qualname__}"
        self.data = _encode({k: v for k, v in vars(mailable).items() if not k.startswith("_")})
        self.to, self.cc, self.bcc, self.mailer = to, cc, bcc, mailer

    async def handle(self) -> None:
        cls = import_string(self.path)
        if not (inspect.isclass(cls) and issubclass(cls, Mailable)):
            raise JobSerialisationError("Refusing to load a non-Mailable class from a queued mail payload.")
        mailable = cls.__new__(cls)
        for k, v in (await _decode(self.data)).items():
            setattr(mailable, k, v)
        await _app().make("mail").mailer(self.mailer).send_now(mailable, self.to, self.cc, self.bcc)


class Mailer:
    def __init__(self, app: Any, name: str, transport: Transport, defaults: dict[str, Any]) -> None:
        self.app, self.name, self.transport, self.defaults = app, name, transport, defaults

    async def send_now(self, mailable: Mailable, to: Any = None, cc: Any = None, bcc: Any = None) -> Assembled:
        assembled = mailable.assemble(self.app.make("view"), self.defaults)
        assembled.to = [*addresses(to), *assembled.to]
        assembled.cc = [*addresses(cc), *assembled.cc]
        assembled.bcc = [*addresses(bcc), *assembled.bcc]
        if not assembled.recipients():
            raise ValueError("The message has no recipients.")
        mime = assembled.to_mime()
        events = self.app.make("events")
        await events.dispatch(MessageSending(mailable, assembled))
        await self.transport.send(mime, assembled.recipients())
        await events.dispatch(MessageSent(mailable, assembled))
        return assembled


class PendingMail:
    def __init__(self, manager: Any, to: Any = None) -> None:
        self.manager, self._to, self._cc, self._bcc, self._mailer = manager, to, None, None, None

    def to(self, recipients: Any) -> "PendingMail":
        self._to = recipients
        return self

    def cc(self, recipients: Any) -> "PendingMail":
        self._cc = recipients
        return self

    def bcc(self, recipients: Any) -> "PendingMail":
        self._bcc = recipients
        return self

    def mailer(self, name: str) -> "PendingMail":
        self._mailer = name
        return self

    async def send(self, mailable: Mailable) -> Assembled:
        return await self.manager.mailer(self._mailer).send_now(mailable, self._to, self._cc, self._bcc)

    async def queue(self, mailable: Mailable, queue: str | None = None, delay: Any = None) -> str | None:
        # recipients set on the mailable itself live in private attributes, which are not serialised: carry them on the job
        job = SendQueuedMailable(
            mailable,
            addresses(self._to) + addresses(mailable.__dict__.get("_to")),
            addresses(self._cc) + addresses(mailable.__dict__.get("_cc")),
            addresses(self._bcc) + addresses(mailable.__dict__.get("_bcc")),
            self._mailer,
        )
        pending = PendingDispatch(job)
        if queue:
            pending.on_queue(queue)
        if delay is not None:
            pending.delay(delay)
        return await pending

    async def later(self, delay: Any, mailable: Mailable, queue: str | None = None) -> str | None:
        return await self.queue(mailable, queue, delay)


class MailManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._mailers: dict[str, Mailer] = {}

    @property
    def config(self) -> dict[str, Any]:
        return self.app.make("config").get("mail", {})

    def mailer(self, name: str | None = None) -> Mailer:
        name = name or self.config.get("default", "log")
        if name not in self._mailers:
            cfg = self.config.get("mailers", {}).get(name)
            if cfg is None:
                raise KeyError(f"Mailer [{name}] is not defined.")
            self._mailers[name] = Mailer(self.app, name, self._transport(cfg), {"from": self._from(), "name": self.app.make("config").get("app.name", "")})
        return self._mailers[name]

    def _from(self) -> Any:
        f = self.config.get("from") or {}
        return (f.get("name", ""), f["address"]) if f.get("address") else None

    def _transport(self, cfg: dict[str, Any]) -> Transport:
        driver = cfg.get("transport")
        if driver == "array":
            return ArrayTransport()
        if driver == "log":
            return LogTransport(self.app, cfg.get("channel"))
        if driver == "smtp":
            return SmtpTransport(**{k: v for k, v in cfg.items() if k in ("host", "port", "username", "password", "encryption", "timeout", "verify_peer")})
        if driver == "failover":
            return FailoverTransport([self.mailer(n).transport for n in cfg.get("mailers", [])])
        if driver == "roundrobin":
            return RoundRobinTransport([self.mailer(n).transport for n in cfg.get("mailers", [])])
        if driver in ("ses", "mailgun", "postmark", "resend", "sendmail"):
            from kitsune.mail import api_transports as api

            if driver == "ses":
                return api.SesTransport(cfg)
            if driver == "sendmail":
                return api.SendmailTransport(cfg.get("path", "/usr/sbin/sendmail -i"))
            secret = cfg.get("secret") or cfg.get("token") or cfg.get("key")
            if not secret:
                raise ValueError(f"The [{driver}] mail transport needs a 'secret' (API key).")
            if driver == "mailgun":
                return api.MailgunTransport(cfg.get("domain", ""), secret, cfg.get("endpoint", "api.mailgun.net"), cfg.get("scheme", "https"))
            if driver == "postmark":
                return api.PostmarkTransport(secret, cfg.get("message_stream"), cfg.get("endpoint", "https://api.postmarkapp.com"))
            return api.ResendTransport(secret, cfg.get("endpoint", "https://api.resend.com"))
        raise ValueError(f"Unsupported mail transport [{driver}].")

    # -- the Laravel API ---------------------------------------------------------------------------------------------
    def to(self, recipients: Any) -> PendingMail:
        return PendingMail(self, recipients)

    def cc(self, recipients: Any) -> PendingMail:
        return PendingMail(self).cc(recipients)

    def bcc(self, recipients: Any) -> PendingMail:
        return PendingMail(self).bcc(recipients)

    async def send(self, mailable: Mailable) -> Assembled:
        """Send a mailable whose recipients are set on the mailable itself (``mailable.to(...)``)."""
        return await self.mailer().send_now(mailable)

    async def queue(self, mailable: Mailable, queue: str | None = None) -> str | None:
        return await PendingMail(self).queue(mailable, queue)

    async def raw(self, text: str, callback: Callable[[Any], Any]) -> Assembled:
        """``Mail.raw("plain body", lambda m: m.to(...).subject(...))``"""
        m = _RawMail(text)
        callback(m)
        return await self.mailer().send_now(m)

    def fake(self) -> "MailFake":
        fake = MailFake(self.app)
        self.app.instance("mail", fake)
        return fake


class _RawMail(Mailable):
    def __init__(self, body: str) -> None:
        self.body = body

    def assemble(self, views: Any, defaults: dict[str, Any]) -> Assembled:
        st = self._state()
        return Assembled(st["subject"] or "", st["from"] or defaults.get("from"), st["reply_to"], addresses(self.__dict__.get("_to")),
                         addresses(self.__dict__.get("_cc")), addresses(self.__dict__.get("_bcc")), None, self.body, st["attachments"])


class MailFake(MailManager):
    """``Mail.fake()``: records sends and queues; nothing leaves the process."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.sent: list[dict[str, Any]] = []
        self.queued: list[dict[str, Any]] = []

    def mailer(self, name: str | None = None) -> Any:
        return self

    async def send_now(self, mailable: Mailable, to: Any = None, cc: Any = None, bcc: Any = None) -> Assembled:
        self.sent.append({"mailable": mailable, "to": addresses(to) + addresses(mailable.__dict__.get("_to")), "cc": addresses(cc), "bcc": addresses(bcc)})
        return None  # type: ignore[return-value]

    async def queue(self, mailable: Mailable, queue: str | None = None) -> str | None:
        self.queued.append({"mailable": mailable, "to": addresses(mailable.__dict__.get("_to")), "cc": [], "bcc": []})
        return "fake"

    def to(self, recipients: Any) -> PendingMail:
        return _FakePending(self, recipients)

    def _match(self, bucket: list[dict[str, Any]], cls: type[Mailable], callback: Callable[[Mailable], bool] | None) -> list[dict[str, Any]]:
        return [e for e in bucket if isinstance(e["mailable"], cls) and (callback is None or callback(e["mailable"]))]

    def assert_sent(self, cls: type[Mailable], callback: Callable[[Mailable], bool] | None = None, times: int | None = None) -> None:
        found = self._match(self.sent, cls, callback)
        assert found, f"The expected [{cls.__name__}] mailable was not sent."
        if times is not None:
            assert len(found) == times, f"[{cls.__name__}] was sent {len(found)} times, expected {times}."

    def assert_sent_to(self, cls: type[Mailable], recipient: str) -> None:
        assert any(recipient in e["to"] for e in self._match(self.sent, cls, None)), f"[{cls.__name__}] was not sent to [{recipient}]."

    def assert_not_sent(self, cls: type[Mailable]) -> None:
        assert not self._match(self.sent, cls, None), f"[{cls.__name__}] was unexpectedly sent."

    def assert_queued(self, cls: type[Mailable], callback: Callable[[Mailable], bool] | None = None) -> None:
        assert self._match(self.queued, cls, callback), f"The expected [{cls.__name__}] mailable was not queued."

    def assert_nothing_sent(self) -> None:
        assert not self.sent and not self.queued, "Mail was sent or queued unexpectedly."


class _FakePending(PendingMail):
    async def send(self, mailable: Mailable) -> Any:
        return await self.manager.send_now(mailable, self._to, self._cc, self._bcc)

    async def queue(self, mailable: Mailable, queue: str | None = None, delay: Any = None) -> str | None:
        mailable.to(addresses(self._to))
        return await self.manager.queue(mailable, queue)
