"""Password reset: the broker (hashed, expiring, throttled tokens) and the ``ResetPassword`` notification."""

from __future__ import annotations

import datetime as _dt
import inspect
import secrets
from typing import Any, Callable

from kitsune.notifications import MailMessage, Notification


class ResetPassword(Notification):
    def __init__(self, token: str) -> None:
        self.token = token

    def via(self, notifiable: Any) -> list[str]:
        return ["mail"]

    def to_mail(self, notifiable: Any) -> MailMessage:
        from kitsune.foundation.application import Application

        app = Application.get_instance()
        url = app.make("url").route("password.reset", {"token": self.token, "email": notifiable.email}, absolute=True) if app.make("router").has_route("password.reset") \
            else f"{app.make('config').get('app.url')}/reset-password/{self.token}?email={notifiable.email}"
        minutes = app.make("config").get("auth.passwords.users.expire", 60)
        return (MailMessage().subject("Reset your password").line("You are receiving this email because we received a password reset request for your account.")
                .action("Reset password", url).line(f"This link will expire in {minutes} minutes.").line("If you did not request a password reset, no further action is required."))


class PasswordBroker:
    RESET_LINK_SENT = "passwords.sent"
    PASSWORD_RESET = "passwords.reset"
    INVALID_USER = "passwords.user"
    INVALID_TOKEN = "passwords.token"
    RESET_THROTTLED = "passwords.throttled"

    def __init__(self, app: Any, name: str = "users") -> None:
        self.app, self.name = app, name

    @property
    def config(self) -> dict[str, Any]:
        return self.app.make("config").get(f"auth.passwords.{self.name}", {})

    def _table(self) -> Any:
        return self.app.make("db").table(self.config.get("table", "password_reset_tokens"))

    def _provider(self) -> Any:
        return self.app.make("auth")._provider(self.config.get("provider", "users"))

    async def _user(self, credentials: dict[str, Any]) -> Any:
        return await self._provider().retrieve_by_credentials({k: v for k, v in credentials.items() if k == "email"})

    async def _recently_created(self, email: str) -> bool:
        row = await self._table().where("email", email).first()
        if row is None or row["created_at"] is None:
            return False
        created = row["created_at"] if isinstance(row["created_at"], _dt.datetime) else _dt.datetime.fromisoformat(str(row["created_at"]))
        return (_dt.datetime.now() - created).total_seconds() < int(self.config.get("throttle", 60))

    async def create_token(self, user: Any) -> str:
        """Create (replacing any earlier) token; only its *hash* is stored."""
        token = secrets.token_urlsafe(40)
        await self._table().where("email", user.email).delete()
        await self._table().insert({"email": user.email, "token": self.app.make("hash").make(token), "created_at": _dt.datetime.now().replace(microsecond=0)})
        return token

    async def token_exists(self, user: Any, token: str) -> bool:
        row = await self._table().where("email", user.email).first()
        if row is None:
            return False
        created = row["created_at"] if isinstance(row["created_at"], _dt.datetime) else _dt.datetime.fromisoformat(str(row["created_at"]))
        if created + _dt.timedelta(minutes=int(self.config.get("expire", 60))) < _dt.datetime.now():
            return False
        return self.app.make("hash").check(token, row["token"])

    async def send_reset_link(self, credentials: dict[str, Any]) -> str:
        user = await self._user(credentials)
        if user is None:
            return self.INVALID_USER
        if await self._recently_created(user.email):
            return self.RESET_THROTTLED
        await user.notify(ResetPassword(await self.create_token(user)))
        return self.RESET_LINK_SENT

    async def reset(self, credentials: dict[str, Any], callback: Callable[[Any, str], Any]) -> str:
        user = await self._user(credentials)
        if user is None:
            return self.INVALID_USER
        if not await self.token_exists(user, str(credentials.get("token", ""))):
            return self.INVALID_TOKEN
        out = callback(user, credentials["password"])
        if inspect.isawaitable(out):
            await out
        await self._table().where("email", user.email).delete()               # a token works exactly once
        return self.PASSWORD_RESET

    async def delete_expired(self) -> int:
        cutoff = _dt.datetime.now() - _dt.timedelta(minutes=int(self.config.get("expire", 60)))
        return await self._table().where("created_at", "<", cutoff).delete()
