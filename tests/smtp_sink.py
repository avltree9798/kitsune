"""A small asyncio SMTP server for tests: EHLO, STARTTLS, AUTH PLAIN/LOGIN, MAIL/RCPT/DATA, implicit TLS."""
import asyncio
import base64
import datetime
import ssl
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def make_certificate(directory: str) -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=1))
            .not_valid_after(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False).sign(key, hashes.SHA256()))
    cert_path, key_path = f"{directory}/cert.pem", f"{directory}/key.pem"
    open(cert_path, "wb").write(cert.public_bytes(serialization.Encoding.PEM))
    open(key_path, "wb").write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    return cert_path, key_path


async def start_tls(writer, context):
    """``StreamWriter.start_tls`` only exists on Python 3.11+; older versions upgrade the transport by hand."""
    if hasattr(writer, "start_tls"):
        await writer.start_tls(context)
        return
    transport = writer.transport
    upgraded = await asyncio.get_running_loop().start_tls(transport, transport.get_protocol(), context, server_side=True)
    writer._transport = upgraded


class SmtpSink:
    def __init__(self, username: str | None = None, password: str | None = None, tls: bool = False, implicit_tls: bool = False) -> None:
        self.username, self.password, self.tls, self.implicit_tls = username, password, tls, implicit_tls
        self.messages: list[dict] = []
        self.commands: list[str] = []
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._dir = tempfile.mkdtemp()
        self._ctx: ssl.SSLContext | None = None

    async def start(self) -> "SmtpSink":
        if self.tls or self.implicit_tls:
            cert, key = make_certificate(self._dir)
            self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._ctx.load_cert_chain(cert, key)
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._ctx if self.implicit_tls else None)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def reply(text: str) -> None:
            writer.write((text + "\r\n").encode())
            await writer.drain()

        await reply("220 sink ESMTP")
        sender, rcpts, authed, secure = None, [], not self.username, self.implicit_tls
        try:
            while line := await reader.readline():
                cmd = line.decode().rstrip("\r\n")
                self.commands.append(cmd.split(" ")[0].upper())
                verb = cmd.upper()
                if verb.startswith("EHLO"):
                    caps = ["250-sink", "250-8BITMIME"] + (["250-STARTTLS"] if self.tls and not secure else []) + (["250-AUTH PLAIN LOGIN"] if self.username else [])
                    await reply("\r\n".join(caps[:-1] + [caps[-1].replace("250-", "250 ", 1)]) if caps else "250 sink")
                elif verb == "STARTTLS":
                    await reply("220 go ahead")
                    await start_tls(writer, self._ctx)
                    secure = True
                elif verb.startswith("AUTH PLAIN"):
                    _, user, pw = base64.b64decode(cmd.split(" ", 2)[2]).split(b"\0")
                    ok = (user.decode(), pw.decode()) == (self.username, self.password)
                    authed = ok
                    await reply("235 ok" if ok else "535 bad credentials")
                elif verb.startswith("AUTH LOGIN"):
                    await reply("334 VXNlcm5hbWU6")
                    user = base64.b64decode((await reader.readline()).strip()).decode()
                    await reply("334 UGFzc3dvcmQ6")
                    pw = base64.b64decode((await reader.readline()).strip()).decode()
                    authed = (user, pw) == (self.username, self.password)
                    await reply("235 ok" if authed else "535 bad credentials")
                elif verb.startswith("MAIL FROM"):
                    if not authed:
                        await reply("530 authentication required")
                        continue
                    sender, rcpts = cmd.split(":", 1)[1].split()[0].strip("<>"), []
                    await reply("250 ok")
                elif verb.startswith("RCPT TO"):
                    rcpts.append(cmd.split(":", 1)[1].strip().strip("<>"))
                    await reply("250 ok")
                elif verb == "DATA":
                    await reply("354 end with <CRLF>.<CRLF>")
                    body = b""
                    while (chunk := await reader.readline()) != b".\r\n":
                        body += chunk[1:] if chunk.startswith(b"..") else chunk
                    self.messages.append({"from": sender, "to": rcpts, "data": body.decode(errors="replace"), "secure": secure})
                    await reply("250 queued")
                elif verb == "RSET":
                    await reply("250 ok")
                elif verb == "QUIT":
                    await reply("221 bye")
                    break
                else:
                    await reply("502 unrecognised")
        finally:
            writer.close()
