from kitsune.foundation.provider import ServiceProvider
from kitsune.mail.manager import MailFake, MailManager, Mailer, MessageSending, MessageSent, PendingMail, SendQueuedMailable
from kitsune.mail.message import Assembled, Attachment, Content, Envelope, InvalidAddress, Mailable
from kitsune.mail.transports import ArrayTransport, FailoverTransport, LogTransport, SmtpTransport, Transport


class MailServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("mail", lambda c: MailManager(c))
        self.app.alias("mail", MailManager)


__all__ = [
    "ArrayTransport", "Assembled", "Attachment", "Content", "Envelope", "FailoverTransport", "InvalidAddress", "LogTransport",
    "MailFake", "MailManager", "MailServiceProvider", "Mailable", "Mailer", "MessageSending", "MessageSent", "PendingMail",
    "SendQueuedMailable", "SmtpTransport", "Transport",
]
